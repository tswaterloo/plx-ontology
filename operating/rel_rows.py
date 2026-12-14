"""The raw relational records (``Rel*`` types: one record per row of a source system's own
relation) and their links, read from the source systems' own rows (``operating.pg.raw_sources``:
``portal.*``, ``filemaker.*``, ``sage.*``), never from the ``Rel*`` mirror rows of
``records`` / ``record_links`` / ``lineage`` (owner 12-14: those 1:1 copies of the raw rows,
~77 GB and most of the store's WAL, go once every reader reads the raw rows instead).

**Which records.** A ``Rel*`` binding (``ontology/schema/generated``) of the Portal reporting
API names one mirror relation and keys its records by the relation's own key: its record id
``<Type>:<binding>:<native key>`` (``ontology.project.object_id_of``) carries the raw row's
``_key`` (``native_key_of``), its handle is the row's ``source_key`` (migration 0131). A
binding whose source has no mirror relation (Business Central's), that keeps only some rows
(``where``) or whose rows the projection collapses (``project.ETL_REINSERTED``) is not mapped:
its records stay read from ``records`` (``Catalog.kept``).

**Which links.** Every declared link type with a ``Rel*`` end whose one binding is a foreign
key (``kind`` fk) between two mapped bindings is found on read, both ways, from the rows'
own cells by the projection's own rules: each pair compared as it declares
(``project._compare_norm``: integer_id, text_id, identifier by the identifier grammar), the
binding's row tests (``project._predicate``), an N:1 key naming several targets listed at the
``lead`` tier (``unique_target``: not linked), as ``project.Projector._emit`` decides. A link
type declared any other way (text match, reviewed, several bindings) is read from
``record_links`` as before and keeps its ``Rel*`` types' rows (``Catalog.kept``).

**Permissions.** Nothing here reads a table: every row comes through the caller's ``read``
(``plx.sql``'s door over the source systems' views: the relations, rows and cells the reader
may read, the people rule), and a link is shown only between two rows the reader reads, its
pair compared on the cells the reader reads (a withheld key cell names no link). A link's
business end must be a record the reader's ``records`` shows. A relation the reader may not
read is said (``Hops.withheld``), never read.

**Finding rows.** ``plx_ops.link_key`` (migration 0134) is a loose key every compare mode's
value shares with its cell; the expression indexes over it (``index_ddl``) find candidate
rows, which are always compared exactly before a link is made.

Evidence: isolated-fixture (``operating/tests/test_rel_rows.py``); the parity with the
stored links is measured by ``tools/rel_rows_rehearsal.py`` on a Spark."""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from operating.pg import raw_sources

# the raw relational records' type prefix (``generic_records.types_sql``'s ``Rel%``)
PREFIX = "Rel"
# the compare modes a link pair declares that this module compares (``_compare_norm``)
COMPARES = frozenset({"integer_id", "text_id", "identifier"})
# the tier a key naming several records is listed at (``project.Projector._emit``)
LEAD = "lead"
# Rel* types a reader still reads in ``records`` by name, with where and why: their rows are
# read from the raw rows everywhere else, and stay in ``records`` (``Catalog.removable``)
RECORDS_READERS = {
    "RelSilverFinishedProducts": "operating/quote_evidence.py finished_products: the quote "
                                 "read runs through the quote door, which sets no source-view "
                                 "settings yet",
}
def page_types() -> frozenset[str]:
    """The types a record page is the page of (``record_pages``: its header view's head
    type, the records ``MEMBERS_SQL`` takes as a page's members)."""
    from operating.pg import business_views as bv
    from operating.pg import record_pages
    return frozenset({bv.VIEWS[record_pages.PO["header"]].reads[0]})


PAGE_TYPES = page_types()
# the ids / keys one statement part carries, and the parts one statement unions (statement
# size only: every batch is read)
BATCH = 1000
PARTS = 200
_NUMERIC = frozenset({"money", "decimal", "integer", "quantity"})
_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_FRACTION = re.compile(r"\.0*$")


def link_key(value: Any) -> Optional[str]:
    """``plx_ops.link_key`` (migration 0134) in Python: the loose lookup key of a cell or a
    normalized value (spaces trimmed, a whole-number fraction dropped, ASCII letters and
    digits only, upper case, leading zeros dropped). Only finds candidates; never decides a
    link. One declared rule changes a value further: ``petra_po`` drops zeros after its
    series ("PO 04821" is PO4821), which a cell keeping them does not share; such a link is
    missed (2 link types; measured by the rehearsal), never made wrongly."""
    if value is None:
        return None
    text = _FRACTION.sub("", str(value).strip(" "))
    return "".join(ch for ch in text if ch.isascii() and ch.isalnum()).upper().lstrip("0")


@dataclass(frozen=True)
class Binding:
    id: str
    type: str
    relation: str                   # the mirror relation (``sage.ar_pjd``, ``public.x``)
    view: str                       # its view (``sage.ar_pjd``, ``portal.x``)
    key: tuple[str, ...]            # the binding key's columns
    props: tuple[tuple[str, str, str, bool], ...] = ()   # (property, column, type, marked)

    @property
    def rel(self) -> bool:
        return self.type.startswith(PREFIX)


@dataclass(frozen=True)
class Pair:
    frm: str
    to: str
    compare: str
    kind: Optional[str]


@dataclass(frozen=True, eq=False)   # one object per link type in a catalog: hashed by identity
class Rule:
    link_type: str
    frm: Binding
    to: Binding
    pairs: tuple[Pair, ...]
    where: tuple[Mapping[str, Any], ...]
    single: bool
    unique_target: bool
    tier: str


@dataclass
class Catalog:
    bindings: dict[str, Binding]                     # every mapped binding (Rel and business)
    rules: list[Rule]
    kept: dict[str, str]                             # Rel type not mapped -> why
    stored: dict[str, str]                           # link type read stored -> why
    retained: dict[str, str] = field(default_factory=dict)   # Rel type kept in records -> why
    out: dict[str, list[Rule]] = field(default_factory=dict)
    into: dict[str, list[Rule]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for r in self.rules:
            self.out.setdefault(r.frm.id, []).append(r)
            self.into.setdefault(r.to.id, []).append(r)

    @property
    def link_types(self) -> frozenset[str]:
        return frozenset(r.link_type for r in self.rules)

    def rel_types(self) -> frozenset[str]:
        """The ``Rel*`` types read from the raw rows (every mapped one)."""
        return frozenset(b.type for b in self.bindings.values() if b.rel)

    def removable(self) -> frozenset[str]:
        """The ``Rel*`` types whose mirror rows nothing needs: mapped, and neither a link
        read stored (its ends must stay records) nor a reader (``RECORDS_READERS``) holds
        them (``retained``)."""
        return self.rel_types() - frozenset(self.retained)

    def binding_of(self, type_id: str) -> Optional[Binding]:
        """The one mapped binding of a ``Rel*`` type read from the raw rows, else None."""
        got = [b for b in self.bindings.values() if b.type == type_id and b.rel]
        return got[0] if len(got) == 1 else None

    def ref(self, record_id: Any) -> Optional[tuple[Binding, str]]:
        """(binding, raw ``_key``) of a ``Rel*`` record id this module reads, else None."""
        from ontology.project import native_key_of
        parts = str(record_id or "").split(":", 2)
        if len(parts) != 3 or not parts[0].startswith(PREFIX):
            return None
        b = self.bindings.get(parts[1])
        if b is None or b.type != parts[0] or not b.rel:
            return None
        return b, native_key_of(str(record_id))

    def ref_of_handle(self, handle: Any) -> Optional[tuple[Binding, str]]:
        """(binding, ``_key``) of a ``Rel*`` record's handle (``source_key``'s form, with or
        without its ``@<version>``), else None."""
        from urllib.parse import unquote
        text = str(handle or "").split("@", 1)[0] if str(handle or "").startswith("api://") \
            else ""
        view = raw_sources.relation_of_key(text) if text else None
        if view is None:
            return None
        hits = [b for b in self.bindings.values() if b.rel and b.view == view]
        if len(hits) != 1:
            return None
        return hits[0], unquote(text.split("/", 3)[3]) if text.count("/") >= 3 else None


_CATALOG: dict[str, Catalog] = {}
_LOCK = threading.Lock()


def catalog() -> Catalog:
    """The mapped bindings and link rules of the compiled schema, built again when a schema
    file changes (their names, sizes and change times: no file is read or hashed per call)."""
    from ontology.schema import SCHEMA_DIR, load_schema, schema_files
    stamp = repr(sorted((str(p), st.st_size, st.st_mtime_ns)
                        for p in schema_files(SCHEMA_DIR) for st in (p.stat(),)))
    with _LOCK:
        got = _CATALOG.get(stamp)
        if got is None:
            _CATALOG.clear()
            got = _CATALOG[stamp] = build_catalog(load_schema())
        return got


def _binding(type_id: str, b: Mapping[str, Any], types: Mapping[str, Any]
             ) -> tuple[Optional[Binding], Optional[str]]:
    from ontology.project import ETL_REINSERTED
    if b.get("source") != "portal_api":
        return None, f"source {b.get('source')} has no mirror relation"
    relation = str(b.get("relation") or "")
    mirror, dot, table = relation.partition(".")
    if not dot or mirror not in raw_sources.SYSTEMS or not table:
        return None, f"relation {relation!r} is no mirror relation"
    if relation in (ETL_REINSERTED.get("portal_api") or {}):
        return None, "its rows are collapsed by natural key (ETL_REINSERTED)"
    if type_id.startswith(PREFIX) and (b.get("where") or b.get("stands_for")):
        return None, "the binding keeps only some rows"
    props: list[tuple[str, str, str, bool]] = []
    for p in (types.get(type_id) or {}).get("properties") or ():
        srcs = [s for s in p.get("sources") or () if s.get("binding") == b["id"]]
        if len(srcs) == 1 and isinstance(srcs[0].get("path"), str):
            props.append((p["name"], srcs[0]["path"], str(p.get("value_type") or "text"),
                          bool(p.get("markings"))))
    return Binding(b["id"], type_id, relation, f"{raw_sources.SYSTEMS[mirror]}.{table}",
                   tuple(b.get("key") or ()), tuple(props)), None


def build_catalog(schema: Any) -> Catalog:
    bindings: dict[str, Binding] = {}
    kept: dict[str, str] = {}
    for bid, (type_id, b) in schema.bindings.items():
        got, why = _binding(type_id, b, schema.object_types)
        if got is not None:
            bindings[bid] = got
        elif type_id.startswith(PREFIX):
            kept.setdefault(type_id, f"binding {bid}: {why}")
    rules: list[Rule] = []
    stored: dict[str, str] = {}
    retained: dict[str, str] = dict(RECORDS_READERS)
    for lid, lt in schema.link_types.items():
        ends = (str(lt.get("from")), str(lt.get("to")))
        if not any(e.startswith(PREFIX) for e in ends):
            continue
        why = None
        lbs = list(lt.get("bindings") or ())
        lb = lbs[0] if len(lbs) == 1 else None
        if lb is None:
            why = f"{len(lbs)} bindings"
        elif lb.get("kind") != "fk":
            why = f"a {lb.get('kind')} link"
        elif lb.get("from_binding") not in bindings or lb.get("to_binding") not in bindings:
            why = "an end's binding is not mapped"
        elif not lb.get("pairs") or any(
                p.get("compare") not in COMPARES or set(p) - {"from", "to", "compare",
                                                              "identifier_kind"}
                for p in lb["pairs"]):
            why = "a pair compared another way"
        elif any("." in str(p["from"]) or "." in str(p["to"]) for p in lb["pairs"]):
            why = "a pair reads a path inside a cell, not a column"
        elif any("via_link" in w for w in lb.get("where") or ()):
            why = "a row test through another link"
        if why is not None:
            stored[lid] = why
            for e in ends:
                if e.startswith(PREFIX):
                    retained.setdefault(e, f"link {lid} stays stored: {why}")
            continue
        rules.append(Rule(
            lid, bindings[lb["from_binding"]], bindings[lb["to_binding"]],
            tuple(Pair(p["from"], p["to"], p["compare"], p.get("identifier_kind"))
                  for p in lb["pairs"]),
            tuple(lb.get("where") or ()), lt.get("cardinality") in ("N:1", "1:1"),
            bool(lb.get("unique_target")), str(lb.get("tier_ceiling") or "verified")))
    for t, why in kept.items():
        retained.setdefault(t, why)
    # a record page's linked items are built in Postgres from records and record_links
    # (``record_pages``): the Rel* ends of its records' links stay records
    for r in rules:
        if r.frm.type in PAGE_TYPES or r.to.type in PAGE_TYPES:
            for b in (r.frm, r.to):
                if b.rel:
                    retained.setdefault(b.type, f"a record page's linked items ({r.link_type}): "
                                                "operating/pg/record_pages.py builds them from "
                                                "records and record_links")
    return Catalog(bindings, rules, kept, stored, retained)


# ------------------------------------------------------------------------------ rows

def _lit(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _arr(values: Iterable[str]) -> str:
    return "ARRAY[" + ", ".join(_lit(v) for v in values) + "]::text[]"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _batches(values: Sequence[Any]) -> list[list[Any]]:
    return [list(values[i:i + BATCH]) for i in range(0, len(values), BATCH)]


def _norm(value: Any, pair: Pair) -> Optional[str]:
    from ontology import project
    norm, _problem = project._compare_norm(value, pair.compare, pair.kind, _normalizer())
    return norm


_NORMALIZER: list[Any] = []


def _normalizer() -> Any:
    if not _NORMALIZER:
        from ontology import project
        _NORMALIZER.append(project._default_normalizer())
    return _NORMALIZER[0]


def _row_ok(row: Mapping[str, Any]) -> bool:
    """A row the source still holds (the records' rule: a row marked missing or deleted is
    not a record)."""
    return not row.get("_missing_from_source_since") and not row.get("_deleted_in_source")


def _junk(text: str) -> bool:
    """``generic_records.junk_sql`` in Python."""
    from operating.pg.generic_records import PLACEHOLDERS
    t = text.strip(" ")
    return (t == "" or not any(ch.isalnum() for ch in t) or t.lower() in PLACEHOLDERS
            or re.fullmatch(r"0+(\.0+)?", t) is not None)


def _day(text: str) -> Optional[str]:
    """``generic_records.DAY`` in Python."""
    if re.match(r"^[12][0-9]{3}-[01][0-9]-[0-3][0-9]", text):
        return text[:10]
    if re.fullmatch(r"[12][0-9]{3}[01][0-9][0-3][0-9]", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return None


def record(b: Binding, key: str, row: Mapping[str, Any],
           entry: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """The record a raw row is, in the shape ``records`` reads (record_id, type, handle,
    label, record_date, system, fields). ``entry``: its type's ``record_types`` row
    (``label_fields`` / ``date_fields``): the label and date read from cells no marking
    covers (the records' rule: a reader-independent name)."""
    from ontology.project import object_id_of
    from operating.pg.generic_views import system_of
    fields: dict[str, Any] = {}
    plain: dict[str, str] = {}
    for name, column, vtype, marked in b.props:
        cell = row.get(column)
        if cell is None:
            continue
        value: Any = cell
        if vtype in _NUMERIC and isinstance(cell, str) and _NUMBER.match(cell.strip()):
            value = json.loads(cell.strip()) if "." not in cell and "e" not in cell.lower() \
                else float(cell)
        fields[name] = value
        if not marked and isinstance(cell, str):
            plain[name] = cell
    label = date = None
    for name in (entry or {}).get("label_fields") or ():
        cell = plain.get(name)
        if cell is not None and not _junk(cell) and len(cell.strip(" ")) >= 2:
            label = cell.strip(" ")
            break
    for name in (entry or {}).get("date_fields") or ():
        cell = plain.get(name)
        if cell is not None and _day(cell) is not None:
            date = _day(cell)
            break
    try:
        rid = object_id_of(b.type, b.id, json.loads(key))
    except ValueError:
        rid = f"{b.type}:{b.id}:{key}"
    return {"record_id": rid, "type": b.type, "handle": raw_sources.source_key(b.view, key),
            "label": label, "record_date": date, "system": system_of(b.id), "fields": fields}


class Hops:
    """One reader's reads of ``Rel*`` rows and links. ``read(sql, step)``: a statement read
    through the reader's door (``plx.sql``'s, as the chain walks), rows as dicts.
    ``refused(views)``: the views of those the reader may not read, with why.
    ``entries``: ``record_types`` rows by type (label and date fields)."""

    def __init__(self, read: Callable[[str, str], list[dict[str, Any]]],
                 refused: Callable[[Sequence[str]], Mapping[str, str]],
                 entries: Callable[[Sequence[str]], Mapping[str, Mapping[str, Any]]],
                 cat: Optional[Catalog] = None,
                 columns: Optional[Callable[[str], Optional[Iterable[str]]]] = None) -> None:
        self.read, self._refused, self._entries = read, refused, entries
        self._columns_of = columns
        self._row_sqls: dict[str, str] = {}
        self.cat = cat or catalog()
        self.withheld: dict[str, str] = {}      # view -> why the reader reads none of it
        self.missing = 0                        # ids asked whose row the reader reads none of
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}   # (binding, _key) -> row
        self._known: dict[str, Optional[dict[str, Any]]] = {}    # record id -> record

    # -- reads ---------------------------------------------------------------------

    def _row(self, b: Binding) -> str:
        """The SQL of a row of ``b``'s view as a walk reads it: its key and removal marks,
        the binding key, every column its links compare or test, and for a Rel* record the
        fields its record shows (label, date and the type's declared facts: the chain's
        ``FACT_KINDS`` and category-like fields); a wide source row read whole cost each
        reader its withholding expressions on every column (12-14). The whole row when the
        type's catalog row or the copy's columns are not known."""
        got = self._row_sqls.get(b.id)
        if got is not None:
            return got
        from operating.ontology_tools_chain import FACT_KINDS
        have = set(self._columns_of(b.view) or ()) if self._columns_of else set()
        entry = (self._entries([b.type]) or {}).get(b.type) if b.rel else {}
        if not have or entry is None:
            sql = "to_jsonb(v)"
        else:
            cols = {"_key", "_missing_from_source_since", "_deleted_in_source", *b.key}
            for r in self.cat.out.get(b.id, ()):
                cols.update(p.frm for p in r.pairs)
                cols.update(str(w.get("path")) for w in r.where)
            for r in self.cat.into.get(b.id, ()):
                cols.update(p.to for p in r.pairs)
            if b.rel:
                def obj(x: Any) -> Any:
                    return json.loads(x) if isinstance(x, str) else x
                wanted = set(obj(entry.get("label_fields")) or ()) | set(
                    obj(entry.get("date_fields")) or ())
                wanted |= {f.get("name") for f in obj(entry.get("fields")) or ()
                           if isinstance(f, Mapping) and f.get("kind") in FACT_KINDS}
                kinds = obj(entry.get("kinds"))
                wanted |= set(kinds) if isinstance(kinds, Mapping) else set()
                cols.update(column for name, column, _t, _m in b.props if name in wanted)
            cols = sorted(c for c in cols if c in have or c.startswith("_"))
            pairs = [f"{_lit(c)}, v.{_q(c)}" for c in cols]
            sql = " || ".join(f"jsonb_build_object({', '.join(pairs[i:i + 40])})"
                              for i in range(0, len(pairs), 40))
        self._row_sqls[b.id] = sql
        return sql

    def _readable(self, views: Iterable[str]) -> set[str]:
        views = sorted(set(views))
        fresh = [v for v in views if v not in self.withheld]
        if fresh:
            for v, why in (self._refused(fresh) or {}).items():
                self.withheld[v] = why
        return {v for v in views if v not in self.withheld}

    def _union(self, parts: list[str], step: str) -> list[dict[str, Any]]:
        """The rows of ``parts`` (SELECTs of one shape), ``PARTS`` per statement."""
        out: list[dict[str, Any]] = []
        for i in range(0, len(parts), PARTS):
            sql = " UNION ALL ".join(parts[i:i + PARTS])
            for r in self.read(sql, step):
                row = r["row"]
                out.append({**r, "row": json.loads(row) if isinstance(row, str) else row})
        return out

    def rows_by_key(self, wanted: Mapping[Binding, Iterable[str]]) -> None:
        """Read the rows of ``wanted`` (binding -> raw keys) the reader reads into the cache."""
        ok = self._readable(b.view for b in wanted)
        parts: list[str] = []
        for b, keys in sorted(wanted.items(), key=lambda kv: kv[0].id):
            todo = sorted({k for k in keys if (b.id, k) not in self._rows})
            if b.view not in ok or not todo:
                continue
            for chunk in _batches(todo):
                parts.append(f"SELECT {_lit(b.id)} AS b, v._key AS k, {self._row(b)} AS row FROM "
                             f"{b.view} v WHERE v._key = ANY({_arr(chunk)})")
        for r in self._union(parts, "chain.raw_rows"):
            self._rows[(r["b"], r["k"])] = r["row"]

    def records(self, ids: Sequence[str], reach: bool = False) -> dict[str, dict[str, Any]]:
        """The ``Rel*`` records of ``ids`` (record ids this module maps) the reader reads,
        from their raw rows; an id whose row the reader reads none of is left out.
        ``reach``: a walk's starts: the catalog rows of every type their links can reach
        are read with theirs (one statement)."""
        wanted: dict[Binding, set[str]] = {}
        for rid in ids:
            got = self.cat.ref(rid)
            if got is not None and rid not in self._known:
                wanted.setdefault(got[0], set()).add(got[1])
        # the catalog rows first: the row read names the columns they declare (``_row``)
        entries = self._entries(sorted(self._reach({b.id for b in wanted}) if reach
                                       else {b.type for b in wanted}))
        self.rows_by_key(wanted)
        for rid in ids:
            if rid in self._known:
                continue
            got = self.cat.ref(rid)
            if got is None:
                continue
            row = self._rows.get((got[0].id, got[1]))
            if row is None or not _row_ok(row):
                self._known[rid] = None
                self.missing += 1
                continue
            self._known[rid] = record(got[0], got[1], row, entries.get(got[0].type))
        return {rid: r for rid in ids if (r := self._known.get(rid)) is not None}

    def _reach(self, bindings: Iterable[str]) -> set[str]:
        """The types of ``bindings`` and of every record their rules can reach: the catalog
        rows a walk will ask for, read in one statement (the caller's ``entries`` keeps
        them)."""
        out: set[str] = set()
        for bid in bindings:
            b = self.cat.bindings.get(bid)
            if b is not None:
                out.add(b.type)
            out.update(r.to.type for r in self.cat.out.get(bid, ()))
            out.update(r.frm.type for r in self.cat.into.get(bid, ()))
        return out

    # -- links ---------------------------------------------------------------------

    @staticmethod
    def _keys(row: Mapping[str, Any], rule: Rule, side: str) -> Optional[tuple[str, ...]]:
        """The normalized pair values of ``row`` on ``side`` ('frm' or 'to'); None when one
        is absent or not of its compare mode (no link, as the projection)."""
        out = []
        for p in rule.pairs:
            norm = _norm(row.get(p.frm if side == "frm" else p.to), p)
            if norm is None:
                return None
            out.append(norm)
        return tuple(out)

    def _matches(self, asks: Sequence[tuple[Rule, str, Sequence[tuple[str, ...]]]], step: str
                 ) -> list[dict[tuple[str, ...], list[tuple[str, dict[str, Any]]]]]:
        """Per ask (rule, side ``frm`` / ``to``, pair values): that side's rows the reader reads
        whose pair values are one of the values, by value; every ask in one statement (a
        hop's lookups are one read). Found by their loose keys (``link_key``: the link-key
        indexes), compared exactly; a row the source no longer holds, or a from row the
        rule's row tests refuse, is none."""
        from ontology.project import _predicate
        ok = self._readable((r.frm if side == "frm" else r.to).view for r, side, _k in asks)
        # per table, its lookups (columns -> loose keys): one part per table, the rows found
        # by ``plx_ops.link_candidates`` (the copy's link-key indexes, a withheld column's
        # too: row keys only) and read through the reader's view by ``_key``
        tables: dict[str, tuple[Binding, dict[tuple[str, ...], set[tuple[str, ...]]]]] = {}
        for rule, side, keys in asks:
            b = rule.frm if side == "frm" else rule.to
            if b.view not in ok or not keys:
                continue
            cols = tuple(p.frm if side == "frm" else p.to for p in rule.pairs)
            got = tables.setdefault(b.id, (b, {}))[1].setdefault(cols, set())
            got.update(tuple(link_key(v) or "" for v in k) for k in keys)
        parts: list[str] = []
        names = sorted(tables)
        for n, bid in enumerate(names):
            b, lookups = tables[bid]
            table = raw_sources.pg_names(b.relation)[2]
            finds = []
            for cols, loose in sorted(lookups.items()):
                for chunk in _batches(sorted(loose)):
                    arrays = ", ".join(_arr(sorted({k[i] for k in chunk}))
                                       for i in range(len(cols)))
                    finds.append(f"SELECT link_candidates({_lit(table)}, {_arr(cols)}, "
                                 f"{arrays})")
            parts.append(f"SELECT {n} AS q, v._key AS k, {self._row(b)} AS row FROM {b.view} v "
                         f"WHERE v._key = ANY(ARRAY({' UNION '.join(finds)}))")
        rows: dict[str, dict[str, dict[str, Any]]] = {}
        for r in self._union(parts, step):
            bid = names[int(r["q"])]
            rows.setdefault(bid, {})[r["k"]] = r["row"]
            self._rows.setdefault((bid, r["k"]), r["row"])
        out: list[dict[tuple[str, ...], list[tuple[str, dict[str, Any]]]]] = []
        for rule, side, keys in asks:
            b = rule.frm if side == "frm" else rule.to
            wanted, mine = set(keys), {}
            for key, row in sorted(rows.get(b.id, {}).items()):
                if not _row_ok(row) or (side == "frm" and not all(_predicate(row, w)
                                                                  for w in rule.where)):
                    continue
                k = self._keys(row, rule, side)
                if k in wanted:
                    mine.setdefault(k, []).append((key, row))
            out.append(mine)
        return out

    def _id(self, b: Binding, key: str, row: Mapping[str, Any]) -> Optional[str]:
        """The record id of ``b``'s raw row: a ``Rel*`` row's by its ``_key``, a business
        record's by its binding key's cells (None when the reader reads one of them NULL)."""
        from ontology.project import object_id_of
        if b.rel:
            try:
                return object_id_of(b.type, b.id, json.loads(key))
            except ValueError:
                return None
        try:   # the copy's key: the mirror's own JSON (a number or a string as served)
            native = json.loads(key)
        except ValueError:
            native = None
        if isinstance(native, dict) and set(native) == set(b.key):
            return object_id_of(b.type, b.id, native)
        if any(row.get(c) is None for c in b.key):
            return None
        return object_id_of(b.type, b.id, {c: _typed(row[c]) for c in b.key})

    def _business_ref(self, rid: str) -> Optional[tuple[Binding, str]]:
        parts = str(rid).split(":", 2)
        if len(parts) != 3:
            return None
        b = self.cat.bindings.get(parts[1])
        if b is None or b.rel or b.type != parts[0]:
            return None
        from ontology.project import native_key_of
        return b, native_key_of(str(rid))

    def _business_rows(self, refs: Mapping[str, tuple[Binding, str]]
                       ) -> dict[str, tuple[str, dict[str, Any]]]:
        """(``_key``, row) of each business record's raw row (by its binding key's columns: a
        business binding's key need not be the copy's ``_key``), as the reader reads it; a
        key that names several live rows is no one row."""
        by: dict[Binding, list[tuple[str, dict[str, Any]]]] = {}
        for rid, (b, key) in refs.items():
            try:
                values = json.loads(key)
            except ValueError:
                continue
            if isinstance(values, dict) and set(values) == set(b.key):
                by.setdefault(b, []).append((rid, values))
        ok = self._readable(b.view for b in by)
        parts = []
        for b, items in sorted(by.items(), key=lambda kv: kv[0].id):
            if b.view not in ok:
                continue
            for rid, values in items:
                cond = " AND ".join(f"v.{_q(c)} = {_lit(_cell_text(values[c]))}" for c in b.key)
                parts.append(f"SELECT {_lit(rid)} AS rid, v._key AS k, {self._row(b)} AS row "
                             f"FROM {b.view} v WHERE {cond}")
        rows: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for r in self._union(parts, "chain.raw_business"):
            rows.setdefault(r["rid"], []).append((r["k"], r["row"]))
        return {rid: live[0] for rid, got in rows.items()
                if len(live := [x for x in got if _row_ok(x[1])]) == 1}

    def edges(self, ids: Sequence[str],
              business: Callable[[Sequence[str]], Mapping[str, Mapping[str, Any]]]
              ) -> list[dict[str, Any]]:
        """Every computed link of the records ``ids`` (``Rel*`` ids, and business records a
        rule names), both ways, in ``record_links``' row shape (``handle`` ``rawlink:...``).
        ``business(ids)``: the business records of those ids the reader's ``records``
        shows (record_id -> its row, with ``handle``): a link with a business end it does not
        show is not shown (the stored link's class holds both ends)."""
        near: dict[str, tuple[Binding, str, dict[str, Any]]] = {}
        wanted: dict[Binding, set[str]] = {}
        biz: dict[str, tuple[Binding, str]] = {}
        for rid in dict.fromkeys(ids):
            got = self.cat.ref(rid) or self._business_ref(rid)
            if got is None or not (self.cat.out.get(got[0].id) or self.cat.into.get(got[0].id)):
                continue
            if got[0].rel:
                wanted.setdefault(got[0], set()).add(got[1])
            else:
                biz[rid] = got
        self._entries(sorted(self._reach({b.id for b in wanted}
                                         | {g[0].id for g in biz.values()})))
        self.rows_by_key(wanted)
        for rid in dict.fromkeys(ids):
            got = self.cat.ref(rid)
            if got is not None and (row := self._rows.get((got[0].id, got[1]))) is not None \
                    and _row_ok(row):
                near[rid] = (got[0], got[1], row)
        for rid, (key, row) in self._business_rows(biz).items():
            near[rid] = (biz[rid][0], key, row)
        from ontology.project import _predicate
        # (rule, from id, to id) of every link found; per rule and from row its targets
        found: set[tuple[Rule, str, str]] = set()
        targets: dict[tuple[str, str], set[str]] = {}
        # every lookup of the hop, both ways, in one read: out, a near row's targets; in, the
        # rows naming a near row and the near row's rivals (every target of the same key)
        plan: list[tuple[str, Rule, dict[tuple[str, ...], list[str]]]] = []
        for direction in ("out", "in"):
            per: dict[Rule, dict[tuple[str, ...], list[str]]] = {}
            for rid, (b, _key, row) in near.items():
                rules = self.cat.out.get(b.id, ()) if direction == "out" else \
                    self.cat.into.get(b.id, ())
                for rule in rules:
                    if direction == "out" and not all(_predicate(row, w) for w in rule.where):
                        continue
                    k = self._keys(row, rule, "frm" if direction == "out" else "to")
                    if k is not None:
                        per.setdefault(rule, {}).setdefault(k, []).append(rid)
            plan += [(direction, r, by) for r, by in sorted(per.items(),
                                                            key=lambda kv: kv[0].link_type)]
        asks: list[tuple[Rule, str, Sequence[tuple[str, ...]]]] = []
        for direction, rule, by_key in plan:
            asks.append((rule, "to", list(by_key)))
            if direction == "in":
                asks.append((rule, "frm", list(by_key)))
        got = self._matches(asks, "chain.raw_links")
        at = 0
        for direction, rule, by_key in plan:
            tos = got[at]
            froms = got[at + 1] if direction == "in" else {}
            at += 2 if direction == "in" else 1
            for k, rids in by_key.items():
                to_ids = [i for t in tos.get(k, ()) if (i := self._id(rule.to, *t))]
                from_ids = rids if direction == "out" else \
                    [i for f in froms.get(k, ()) if (i := self._id(rule.frm, *f))]
                for frm in from_ids:
                    targets.setdefault((rule.link_type, frm), set()).update(to_ids)
                    for to in (to_ids if direction == "out" else rids):
                        found.add((rule, frm, to))
        far_biz = sorted({i for rule, f, t in found for b, i in ((rule.frm, f), (rule.to, t))
                          if not b.rel})
        shown = dict(business(far_biz)) if far_biz else {}
        out: list[dict[str, Any]] = []
        for rule, frm, to in sorted(found, key=lambda x: (x[0].link_type, x[1], x[2])):
            if (not rule.frm.rel and frm not in shown) or (not rule.to.rel and to not in shown):
                continue
            tier = rule.tier
            if rule.single and len(targets.get((rule.link_type, frm), ())) > 1:
                if rule.unique_target:
                    continue
                tier = LEAD
            out.append({"handle": f"rawlink:{frm}/{rule.link_type}/{to}",
                        "link_type": rule.link_type, "tier": tier, "from_id": frm,
                        "from_type": rule.frm.type, "from_handle": self._handle(frm, rule.frm,
                                                                                shown),
                        "to_id": to, "to_type": rule.to.type,
                        "to_handle": self._handle(to, rule.to, shown)})
        return out

    def _handle(self, rid: str, b: Binding, shown: Mapping[str, Mapping[str, Any]]
                ) -> Optional[str]:
        if b.rel:
            got = self.cat.ref(rid)
            return raw_sources.source_key(b.view, got[1]) if got else None
        rec = shown.get(rid)
        return rec.get("handle") if isinstance(rec, Mapping) else None


def _cell_text(value: Any) -> str:
    """A key value as the raw copy's text cell holds it (``raw_sources.cell``)."""
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _typed(cell: Any) -> Any:
    """A raw text cell as the mirror's JSON value (a key's canonical JSON reads numbers as
    numbers): a JSON number, boolean or null text is that value, anything else the text."""
    if isinstance(cell, str) and (cell in ("true", "false", "null") or _NUMBER.match(cell)):
        try:
            return json.loads(cell)
        except ValueError:
            return cell
    return cell


# ------------------------------------------------------------------------------ indexes

def index_columns(relation: str, masked: Iterable[str] = ()
                  ) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """(the column tuples of the mirror relation ``relation`` whose link keys a computed
    link looks up: one expression index each, a tuple another one starts with left out;
    none withheld: ``plx_ops.link_candidates`` reads the stored columns themselves)."""
    hidden = set(masked)
    want: list[tuple[str, ...]] = []
    for r in catalog().rules:
        for b, cols in ((r.frm, tuple(p.frm for p in r.pairs)),
                        (r.to, tuple(p.to for p in r.pairs))):
            if b.relation == relation and cols not in want:
                want.append(cols)
    want = [c for c in want if not any(o != c and o[:len(c)] == c for o in want)]
    # every one, a withheld column's too: ``plx_ops.link_candidates`` reads the stored column
    # (the view's withholding expression is applied when the rows are read by ``_key``)
    del hidden
    return sorted(want), []


def index_name(table: str, cols: Sequence[str], tag: str = "") -> str:
    """A link-key index's name: the table, the columns' digest (stable across runs) and a
    copy's tag (a whole copy's new table names its own)."""
    import hashlib
    digest = hashlib.sha256("\0".join(cols).encode()).hexdigest()[:8]
    return f"{table[:40]}_{tag + '_' if tag else ''}lk{digest}"


def index_sql(table: str, cols: Sequence[str], name: str, concurrently: bool = False) -> str:
    """The link-key index on ``raw_store.<table>`` over ``cols`` (``plx_ops.link_key`` of
    each), in the database's default tablespace (the fast disk: read at random)."""
    exprs = ", ".join(f"plx_ops.link_key({_q(c)})" for c in cols)
    return (f"CREATE INDEX {'CONCURRENTLY ' if concurrently else ''}{_q(name)} ON "
            f"{raw_sources.STORE}.{_q(table)} ({exprs})")


_LINK_EXPR = re.compile(r'link_key\(("(?:[^"]|"")*"|[a-z_][a-z0-9_$]*)\)')


def _have(pg: Any, table: str) -> set[tuple[str, ...]]:
    """The link-key column tuples ``raw_store.<table>`` holds a valid index on."""
    out: set[tuple[str, ...]] = set()
    for (ddl,) in pg.execute(
            "SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i WHERE i.indrelid = "
            "to_regclass(%s) AND i.indisvalid", (f"{raw_sources.STORE}.{_q(table)}",)):
        cols = tuple(c[1:-1].replace('""', '"') if c.startswith('"') else c
                     for c in _LINK_EXPR.findall(ddl or ""))
        if cols:
            out.add(cols)
    return out


def ensure_indexes(dsn: str, *, dry_run: bool = False, only: Sequence[str] = ()
                   ) -> list[dict[str, Any]]:
    """Every raw copy holds the link-key indexes its relation's computed links look up
    (``index_columns``): a missing one is built CONCURRENTLY (readers and the sync go on),
    one at a time, each after the WAL budget allows (``wal_budget``: the standby's stream is
    paid egress). ``dry_run``: what would be built, with the copy's row count. One line per
    index (built, failed, planned or withheld: a column some row withholds)."""
    import psycopg
    out: list[dict[str, Any]] = []
    with psycopg.connect(dsn, autocommit=True) as pg:
        rows = pg.execute(f"SELECT relation, store_table, masked, rows FROM "
                          f"{raw_sources.STORE}.relations ORDER BY relation").fetchall()
        for relation, table, masked, count in rows:
            if only and relation not in only:
                continue
            usable, withheld = index_columns(relation, masked or ())
            for cols in withheld:
                out.append({"relation": relation, "columns": list(cols), "mode": "withheld"})
            have = _have(pg, table) if usable else set()
            for n, cols in enumerate(c for c in usable if c not in have):
                name = index_name(table, cols)
                line: dict[str, Any] = {"relation": relation, "columns": list(cols),
                                        "rows": int(count or 0), "index": name}
                if dry_run:
                    out.append({**line, "mode": "planned"})
                    continue
                from operating.pg import wal_budget
                wal_budget.Budget.for_conn(pg, job="rel_rows_indexes", check_seconds=0).wait(
                    max_seconds=wal_budget.max_wait_seconds())
                started = time.monotonic()
                try:
                    pg.execute("SET lock_timeout = '5s'")
                    pg.execute(index_sql(table, cols, name, concurrently=True))
                    out.append({**line, "mode": "built",
                                "seconds": round(time.monotonic() - started, 1)})
                except psycopg.Error as exc:
                    # an interrupted CONCURRENTLY build leaves an invalid index: dropped by
                    # name (ours, just made), said, and the run goes on to the next copy
                    pg.execute(f"DROP INDEX CONCURRENTLY IF EXISTS "
                               f"{raw_sources.STORE}.{_q(name)}")
                    out.append({**line, "mode": "failed",
                                "error": f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"})
                print(json.dumps(out[-1]), flush=True)
            if not dry_run and any(x.get("mode") == "built" and x["relation"] == relation
                                   for x in out):
                # the planner's statistics of the new key expressions (else it guesses)
                pg.execute(f"ANALYZE {raw_sources.STORE}.{_q(table)}")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import os
    ap = argparse.ArgumentParser(prog="python3 -m operating.rel_rows")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ix = sub.add_parser("indexes", help="build the raw copies' missing link-key indexes")
    ix.add_argument("--dsn", default=os.environ.get("PLX_PG_DSN", "postgresql:///plx"))
    ix.add_argument("--dry-run", action="store_true")
    ix.add_argument("--only", action="append", default=[])
    sub.add_parser("catalog", help="what is read from the raw rows and what stays stored")
    args = ap.parse_args(argv)
    if args.cmd == "catalog":
        cat = catalog()
        print(json.dumps({"rel_types_raw": len(cat.rel_types()), "rules": len(cat.rules),
                          "removable": sorted(cat.removable()), "not_mapped": cat.kept,
                          "retained": cat.retained, "stored_link_types": cat.stored},
                         indent=1, sort_keys=True))
        return 0
    got = ensure_indexes(args.dsn, dry_run=args.dry_run, only=args.only)
    return 1 if any(g["mode"] == "failed" for g in got) else 0


if __name__ == "__main__":
    raise SystemExit(main())
