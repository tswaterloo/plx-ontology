"""The curated business views (schema ``biz``): one row per real-world thing, built in
Python over the served ontology and read by ``plx.business``.

Each view is a plain table ``biz.<view>``: the rows are computed here whole (the ontology's
own Python rules decide statuses, values and lateness) and copied into an UNLOGGED
``biz.<view>_next`` (no WAL); then, in one transaction, only the rows that differ are
applied to the served table (``business_views_access.apply_changed``: unchanged rows write
nothing, so nothing is streamed to the standbys for them; 12-05 whole rebuilds were ~60% of
the box's WAL). A first build or a column change swaps the staged table in whole instead
(made logged, live renamed away, _next renamed live). Either way a reader sees the old rows
or the new ones, never a part.

What every build holds to:
- Only records their source still holds: each type's records are listed with the store's
  own removal predicate (``ontology.store.removed_ids_sql``, the one
  ``proactive_engine._Store`` reads through: removed, source-deleted or missing from the
  source); a document a model reading types as another type than the stored one is read
  as that type, not the stored one (``document_readings.retyped_ids``); a link counts only
  when both of its ends are held.
- One row per real thing: records of one type joined by an identity link
  (``identity_link_type``) at an identity tier, every evidence handle a business system's,
  neither end of a never-authority lineage, are one cluster. No copy outranks another: a
  column holds a value only when every copy stating it states the same (``shown``); where
  they differ none is picked: a text column (name, code, status) shows every copy's text
  joined, "Croda Canada / CRODA" (``every_text``), a number, day, flag or currency is
  empty, never a silent blank: each such column is listed in the row's ``value_disputes``
  with every copy's value and system (``row_disputes``), so a reader says "Portal: On-Hold;
  FileMaker: Released" beside it. Every copy's statement of a property (its system,
  record handle, field, value and capture time) is in the row's ``value_copies`` (a marked
  copy in ``value_copies_marked``) whenever two or more copies state it, so a reader sees
  them all. The copies are listed by record id, a staging copy last (``listing_key``); the
  first names the row (``handle``).
- Money is never mixed: every money column has its currency column beside it.
- Door v2 (ARCH-FINAL section 14): a view table holds its business columns, ``handle``, its
  keys (``customer_handle``, ...) and three permission columns decided once here:
  ``access_class`` (the id in ``<schema>.access_classes`` of the row's audience keys, every
  copy's and every linked record's, and record markings, of every version a value was read
  from and every link followed; ids are append-only, shared by every view),
  ``col_class`` (the id in ``<schema>.col_classes`` of the row's per-column markings and
  needs: what a column read from a record the row is not, a mailed promise date, requires;
  ``business_views_access`` states the classes contract) and ``ai_ok`` (always true now: the owner dropped the Freightcom rule 11-23; a text column or
  the handle, ``image_ocr_gpu.FREIGHTCOM``: no Freightcom row reaches a
  model). Lineage (object ids, per-column cites [handle, field_path], systems, copies) is
  in ``<schema>.lineage`` by (view, handle). A row made from an object of
  ``ontology.people_excluded_objects`` (an excluded person's own data): the owner's alone.

Build: ``python3 -m operating.pg.business_views build [--view NAME]...`` (niced; read-only
reads, one write transaction per view); ``refresh`` rebuilds only the views whose input
types the change feed shows moved (else the store ``stamp``) or whose day changed (``plx-business-views.timer`` after the deltas); ``status``
prints biz.state."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field as dc_field
from decimal import Decimal
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from operating.pg import party_keys
# between the texts of a text column whose copies state different ones (``every_text``;
# a reader matches a code on any of them with ``copies_sql.one_of``)
from operating.pg.copies_sql import JOIN_SEP
from operating.pg.order_state import last_activity, open_state, settle_days_of
from operating.pg.record_class import (CLASS_COLS, CLASS_INHERIT, bc_only, classed_rows, classify,
                                       default_rule)
from operating.pg.business_views_contract import (  # noqa: F401  (split out: the contract)
    BLANKS, BUSINESS_TZ, MISSING_TEXT, RECORD_GRAIN, _CUR, _ISO, _XML_ESCAPE, _YMD, _text, cents,
    clear_money, contract_rows, grain_of, money, paired_currency_rows,
    stated_rows, to_currency, to_date, to_decimal, union_marks)

SERVED_SCHEMA = "biz"   # migration 0041's schema, the one Ask reads when nothing else is set


def _schema_from_env() -> str:
    """``PLX_BIZ_SCHEMA`` names another schema to build into and read from (a scratch copy
    for a benchmark beside the served one); unset = ``biz``. A name that is not a plain
    lower-case identifier fails closed (it is spliced into SQL)."""
    name = os.environ.get("PLX_BIZ_SCHEMA", "").strip() or SERVED_SCHEMA
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) or name in ("public", "pg_catalog",
                                                                     "information_schema"):
        raise ValueError(f"PLX_BIZ_SCHEMA must be a plain lower-case schema name, not {name!r}")
    return name


SCHEMA = _schema_from_env()
IDENTITY_TIERS = ("verified", "reviewed")
SOLID_TIERS = ("verified", "reviewed", "corroborated")
CORROBORATED_TIER = "corroborated"
# Corroborated identity links that cluster cross-system copies (guarded against merging two
# system-of-record copies, and never touching NEVER_AUTHORITY_LINEAGES):
# SalesOrder.erp_order joins FileMaker order_entry.erpcode -> Sage oe_order_header.ordnumber.
CORROBORATED_IDENTITY_LINKS = frozenset({"SalesOrder.erp_order"})
BUSINESS_SCHEMES = ("api", "bc", "mc")
NEVER_AUTHORITY_LINEAGES = ("gold_native_staging",)
_NEVER_AUTHORITY_SET = frozenset(NEVER_AUTHORITY_LINEAGES)
STRUCTURAL_POSTING_SUFFIX = ".bc_posted_as"


def listing_key(rec: "Rec") -> tuple[bool, str]:
    """The order a thing lists its copies in (which names the row, never which value shows):
    by record id, a staging copy (a ``NEVER_AUTHORITY_LINEAGES`` lineage: a record the
    Portal's migration minted, e.g. its ``fm-bulk-<id>`` item under a code of its own beside
    FileMaker's) after the others."""
    return (not _NEVER_AUTHORITY_SET.isdisjoint(rec.lineages), rec.object_id)


def _is_structural_posting_link(link_type: str) -> bool:
    """Structural ERP posting identity links (e.g. ``Product.bc_posted_as``) written by
    the BC entity map."""
    return link_type.endswith(STRUCTURAL_POSTING_SUFFIX)


# the common columns every view carries after its own
COMMON = (("handle", "text"), ("access_class", "integer"), ("col_class", "integer"),
          ("ai_ok", "boolean"))
LINEAGE_COLS = ("view", "handle", "object_ids", "read_ids", "col_objects", "cites", "systems",
                "copies")
# indexed columns besides handle, the keys (*_handle) and the dates: what pages filter on
STATUS_COLS = ("status", "order_status", "po_status", "verdict", "aging_bucket",
               "item_kind", "item_type")
NAME_COLS = ("name", "customer", "supplier", "item_name", "customer_chain", "chain",
             "list_name", "site", "title", "project", "bucket")
# numbers and codes, indexed bytewise (``text_pattern_ops``): an equality or a prefix range
# on one reaches the index through the guarded views (leakproof operators), as the search
# box's number lookups do (``page_reads._find_sql``)
NUMBER_COLS = ("order_number", "customer_po", "po_number", "supplier_po_number",
               "portal_po_number", "invoice_number", "document_number", "shipment_number",
               "tracking_number", "receipt_number", "batch_code", "lot_number", "item_code",
               "source_item_code", "customer_code", "supplier_code", "vendor_number",
               "bill_number", "quote_number", "item_id", "list_id")
CLASS_MAX = 2**31 - 1   # integer ids (the canonical classes contract, migration 0041)
EXCLUDED_TABLE = "ontology.people_excluded_objects"
STREAM_BATCH = 20_000   # rows per server-cursor batch of a whole-type read
ID_BATCH = 1000         # record ids one read of named records carries (statement size)
UNRESOLVED = "*unresolved*"   # a read whose record is not known: never readable
SQL_TYPES = {"text": "text", "money": "numeric", "numeric": "numeric", "date": "date",
             "integer": "integer", "boolean": "boolean", "currency": "text",
             "timestamp": "timestamptz", "list": "text[]", "jsonb": "jsonb"}
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
NATIONAL = "Customer.national_account"
NATIONAL_TYPE = "RelSageArNat"
NATIONAL_TIERS = (*SOLID_TIERS, "stored_by_text_join")   # Sage's own key, stored
BILL_TO = "Customer.billed_to"
CHAIN_COL = ("customer_chain", "text", "the customer's chain or parent account (its Sage "
             "national account, else the customer it is billed to, else the chain its "
             "store-account name states): a chain's store accounts share it")


# A customer or supplier is held as several copies (Sage, Portal, FileMaker, each BC company);
# settled identity links join few of them. A party type also merges by a declared, general
# rule (never a name list): a stored-key link (stored_by_text_join, corroborated); a lead
# identity link whose two records state the same code and the same name; and two parties of
# the same name whose lead links reach only each other (the name names one party both ways).
# Two system-of-record accounts (two Sage customers) are never merged by these rules.
PARTY_KEY_TIERS = ("stored_by_text_join", "corroborated")
LEAD_TIER = "lead"


@dataclass(frozen=True)
class PartyMerge:
    code_props: tuple[str, ...]
    name_prop: str = "name"
    record_system: str = "sage"


PARTY_MERGE = {"Customer": PartyMerge(("erp_code", "code")),
               "Supplier": PartyMerge(("code",))}
MERGE_RULES_DOC = ("which rules joined its copies: identity_link (a settled identity link), "
                   "stored_key (a stored-key identity link), same_code_and_name (identical "
                   "code and normalized non-generic name across distinct systems or BC "
                   "companies, with or without a lead link), same_name "
                   "(a lead identity link between two parties of the same name whose lead "
                   "links reach only each other); empty: one copy. Two Sage accounts never "
                   "merge by these rules")


def _norm_name(raw: Any) -> str:
    return " ".join(re.sub(r"[^0-9a-z]+", " ", str(raw or "").casefold()).split())


def _first_text(rec: "Rec", props: Sequence[str]) -> str:
    for prop in props:
        cell = rec.cell(prop)
        text = _text(cell.value) if cell is not None else None
        if text:
            return text.upper()
    return ""


_GENERIC_PARTY_NAMES = frozenset({
    "unknown", "misc", "miscellaneous", "other", "none", "n a", "na",
    "tbd", "test", "default", "cash", "cash sales", "walk in", "various",
})


def _non_generic_name(norm: str) -> bool:
    return len(norm) >= 2 and not norm.isdigit() and norm not in _GENERIC_PARTY_NAMES


def _bc_company(rec: "Rec") -> str | None:
    """Distinct BC company key for a BC record: prefer the canonical company segment
    of its ``bc://env/<company_guid>/...`` handle, then its ``bc:<company>/...``
    audience key, then a unique ``bc_*`` lineage; None when not determinable."""
    for h in sorted(rec.handles):
        if h.startswith("bc://"):
            parts = h[5:].split("/")
            if len(parts) >= 2 and parts[1]:
                return parts[1]
    if rec.audience_key.startswith("bc:"):
        comp = rec.audience_key[3:].split("/", 1)[0]
        if comp:
            return comp
    bc_lins = sorted(lin for lin in rec.lineages if lin.startswith("bc_"))
    if len(bc_lins) == 1:
        return bc_lins[0]
    return None


def party_merge(spec: PartyMerge, recs: Mapping[str, "Rec"],
                held: Mapping[str, list[tuple[str, str, str]]],
                union: Callable[[str, str, bool], bool], find: Callable[[str], str],
                link_marks: dict[str, set[str]], rule_of: dict[str, set[str]]) -> None:
    """Merge a party type's copies by ``PARTY_MERGE``'s rule (see above) into ``union``."""
    for tier in PARTY_KEY_TIERS:
        for a, b, marks in held.get(tier, ()):
            if union(a, b, True):
                link_marks[a].add(marks)
                rule_of[a].add("stored_key")
    name = {oid: _norm_name(r.cell(spec.name_prop).value if r.cell(spec.name_prop) else None)
            for oid, r in recs.items()}
    code = {oid: _first_text(r, spec.code_props) for oid, r in recs.items()}
    named: list[tuple[str, str, str]] = []
    for a, b, marks in sorted(held.get(LEAD_TIER, ())):
        if not name[a] or name[a] != name[b]:
            continue
        if code[a] and code[a] == code[b]:
            if union(a, b, True):
                link_marks[a].add(marks)
                rule_of[a].add("same_code_and_name")
        else:
            named.append((a, b, marks))
    # Cross-system and BC multi-company copies sharing identical non-empty code AND identical
    # non-generic normalized name (guarded per slot and against two Sage clusters).
    party_keys.merge_same_code_name(
        recs, code, name, record_system=spec.record_system,
        never_authority=_NEVER_AUTHORITY_SET, system_of=system_of, bc_company=_bc_company,
        non_generic=_non_generic_name, union=union, find=find, rule_of=rule_of)
    # Same normalized non-generic name across systems (connected components of lead links):
    # - 2-cluster components (unambiguous 1-to-1 pair): merge (guarded against 2 Sage accounts).
    # - 3+-cluster components (e.g. 3-5 copy supplier cliques across Portal/FM/BC companies):
    #   merge when the component holds at most one system-of-record (Sage) cluster and no two
    #   distinct clusters hold conflicting non-empty codes in the same system/BC-company.
    adj: dict[str, set[str]] = defaultdict(set)
    comp_edges: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for a, b, marks in named:
        if not _non_generic_name(name[a]):
            continue
        ra, rb = find(a), find(b)
        if ra != rb:
            adj[ra].add(rb)
            adj[rb].add(ra)
            comp_edges[ra].append((a, b, marks))
            comp_edges[rb].append((a, b, marks))
    if not adj:
        return
    cluster_recs: dict[str, list["Rec"]] = defaultdict(list)
    for oid, rec in recs.items():
        r = find(oid)
        if r in adj:
            cluster_recs[r].append(rec)
    visited: set[str] = set()
    for start in sorted(adj):
        if start in visited:
            continue
        comp: list[str] = []
        stack = [start]
        visited.add(start)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in sorted(adj[cur]):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        if len(comp) >= 3:
            sage_clusters = sum(
                1 for r in comp
                if any(system_of(rec.binding) == spec.record_system for rec in cluster_recs[r])
            )
            if sage_clusters > 1:
                continue
            # Check for conflicting codes across distinct clusters within the same system
            # (or same BC company for BC records).
            bucket_codes: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
                lambda: defaultdict(set))
            for r in comp:
                for rec in cluster_recs[r]:
                    c = code[rec.object_id]
                    if not c:
                        continue
                    sys = system_of(rec.binding)
                    bkey = (sys, _bc_company(rec) or "") if sys == "bc" else (sys, "")
                    bucket_codes[bkey][c].add(r)
            conflict = False
            for _bkey, by_code in bucket_codes.items():
                if len(by_code) > 1:
                    # Distinct codes in the same bucket across different clusters -> ambiguous
                    all_roots = set().union(*by_code.values())
                    if len(all_roots) > 1:
                        conflict = True
                        break
            if conflict:
                continue
        seen_edges: set[tuple[str, str, str]] = set()
        for r in sorted(comp):
            for edge in comp_edges[r]:
                if edge in seen_edges:
                    continue
                seen_edges.add(edge)
                a, b, marks = edge
                if find(a) == find(b):
                    continue
                if union(a, b, True):
                    link_marks[a].add(marks)
                    rule_of[a].add("same_name")


def handle_col(party: str, how: str) -> tuple[str, str, str]:
    """The ``<party>_handle`` column: the key of the party's own view row."""
    return (f"{party}_handle", "text",
            f"the {party}s row it belongs to (join {party}s on {party}s.handle): the one "
            f"real {party} reached through {how}; empty when there is no such link or the "
            f"links reach two different {party}s")


# --------------------------------------------------------------------------- records

@dataclass(slots=True)
class Cell:
    value: Any
    num: Any
    currency: str | None
    field_path: str
    recorded_at: Any   # when the store recorded the statement (value_sources.recorded_at)
    marks: str
    handle: str
    unit: str | None = None
    tax_basis: str | None = None
    lineage: str | None = None

    def row(self, rec: "Rec", prop: str) -> dict[str, Any]:
        """The cell as the ontology's value rows state it (``order_value`` reads these)."""
        return {"value": self.value, "currency": self.currency, "unit": self.unit,
                "tax_basis": self.tax_basis, "lineage": self.lineage, "property": prop,
                "object_id": rec.object_id, "l1_handle": self.handle,
                "field_path": self.field_path, "markings": self.marks}


@dataclass(slots=True)
class Rec:
    object_id: str
    object_type: str
    binding: str
    audience_key: str
    handles: dict[str, str] = dc_field(default_factory=dict)   # handle -> version markings
    lineages: set[str] = dc_field(default_factory=set)
    cells: dict[str, list[Cell]] = dc_field(default_factory=dict)

    def cell(self, prop: str) -> Cell | None:
        got = self.cells.get(prop)
        return got[0] if got else None

    def rows(self, props: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
        """Every held cell of ``props`` as value rows, by property."""
        return {p: [c.row(self, p) for c in self.cells[p]] for p in props if p in self.cells}


def system_of(binding: str) -> str:
    from operating.order_value import record_system   # the one system rule
    return record_system(binding)


def _marks_size(marks: str) -> int:
    try:
        return len(json.loads(marks or "[]"))
    except ValueError:
        return 99


def _marks(prefix: str, values: Sequence[str]) -> str:
    """Named placeholders for a short list (a JSON-list parameter would make the read run
    whole client side instead of streaming from a server cursor)."""
    return ", ".join(f":{prefix}{i}" for i in range(len(values))) or "NULL"


def _binds(prefix: str, values: Sequence[str]) -> dict[str, str]:
    return {f"{prefix}{i}": v for i, v in enumerate(values)}


def cells_sql(props: Sequence[str], extra: str = "") -> str:
    """Every current cell of ``props`` of the records of type ``:t``, with its source's
    capture time (``value_sources.recorded_at``) and lineage; ``extra``: more selected
    columns. The one cell read of the business views (``Reader.records`` and the readers
    that keep other handle schemes). No precedence column: no copy or source outranks
    another."""
    return ("SELECT o.object_id, o.binding_id, o.audience_key, " + extra
            + "v.l1_handle, v.markings AS vm, COALESCE(s.lineage, v.lineage) AS lineage, "
            "f.property, f.field_path, c.value, c.value_num, c.currency, s.recorded_at, "
            "k.markings AS km, k.unit, k.tax_basis "
            "FROM objects o JOIN object_versions v ON v.object_id = o.object_id "
            "AND v.superseded_at IS NULL "
            "JOIN value_sources s ON s.ver = v.ver AND s.superseded_at IS NULL "
            # per source its own cells by the (src, field) key: a plain join let the
            # planner hash-join a whole-table scan of value_cells (30 GB served; 14+ min
            # for 122k Sage AR documents on a loaded box, 23 s this way)
            "CROSS JOIN LATERAL (SELECT c.value, c.value_num, c.currency, c.field, c.kind "
            "FROM value_cells c WHERE c.src = s.src OFFSET 0) c "
            "JOIN value_fields f ON f.field = c.field "
            "JOIN value_kinds k ON k.kind = c.kind "
            f"WHERE o.object_type = :t AND f.property IN ({_marks('p', props)})")


def add_cell(rec: "Rec", row: Mapping[str, Any], handle: str, lineage: str | None,
             same: Callable[[Any, Any], Any]) -> None:
    """``row`` of ``cells_sql`` as a cell of ``rec`` (``same``: the build's text pool)."""
    rec.cells.setdefault(same(row["property"], row["property"]), []).append(Cell(
        row["value"], row["value_num"], same(row["currency"], row["currency"]),
        same(row["field_path"] or "", row["field_path"] or ""),
        same(row["recorded_at"], row["recorded_at"]),
        same(row["km"] or "[]", row["km"] or "[]"), handle,
        same(row["unit"], row["unit"]), same(row["tax_basis"], row["tax_basis"]), lineage))


def order_cells(recs: Iterable["Rec"]) -> None:
    """Each record's cells of a property in one fixed order: of two versions holding one,
    the less marked version's first, then by field path, handle and value (no source
    outranks another; every cell is listed in ``value_copies``)."""
    for rec in recs:
        for cells in rec.cells.values():
            cells.sort(key=lambda c: (_marks_size(rec.handles.get(c.handle, "")),
                                      c.field_path, c.handle, str(c.value)))


class Reader:
    """Read-only reads of the served ontology for a build, over a ``PgCompatConnection``
    (the store's own SQL dialect: the removal predicate is the store's, as written)."""

    def __init__(self, conn: Any, schema: Any) -> None:
        self.conn = conn
        self.schema = schema
        # caches of one build, each value kept with what it was read from
        # (``business_views_reads.cached``)
        self._removed: dict[str, Any] = {}
        self._hidden: dict[str, Any] = {}
        self._memo: dict[str, Any] = {}
        # each link type's rows, read once for every view this Reader builds, and the
        # refresh's folder sharing them across its processes (``link_share``)
        self._link_cache: dict[str, list[tuple[str, str, str, str, str]]] = {}
        self.share: Any = None
        from operating.pg.raw_cells import RawCells
        # the Rel* records' cells come from the source systems' own rows (``raw_cells``)
        self.raw = RawCells(getattr(conn, "dsn", None), schema)

    def memo(self, key: str, make: Callable[[], Any]) -> Any:
        """What two views of one build share (read once per build; what it read is
        counted in every view that takes it: ``business_views_reads.cached``)."""
        from operating.pg import business_views_reads as reads
        return reads.cached(self._memo, key, make)

    def removed(self, object_type: str) -> frozenset[str]:
        from operating.pg import business_views_reads as reads

        def make() -> frozenset[str]:
            from ontology import store as ostore
            sql = ostore.removed_ids_sql(object_type_sql=":t")
            return frozenset(row[0] for row in self.conn.execute(sql, {"t": object_type}))
        return reads.cached(self._removed, object_type, make)

    def hidden(self) -> frozenset[str]:
        """The objects a typed read leaves out of their stored type because a model reading
        of their document types them otherwise (``document_readings.retyped_ids``: the
        reading supersedes the title rule's type). Each stays readable as itself everywhere
        (records, search, opening it); only a view of its stored type no longer counts it."""
        from operating.pg import business_views_reads as reads

        def make() -> frozenset[str]:
            from operating import document_readings
            from operating.pg import own_issued
            # the hide list's rows no reading has retired yet stay out, as before readings
            return frozenset(document_readings.retyped_ids(self.conn) | own_issued.hidden_ids())
        return reads.cached(self._hidden, "hidden", make)

    def records(self, object_type: str, props: Sequence[str], *,
                include_empty: bool = False) -> dict[str, Rec]:
        """The held records of a type with their current cells of ``props`` (each record's
        cells per property in ``order_cells``'s order, each with its capture time). When ``props`` is empty or ``include_empty`` is true, held
        records carrying none of ``props`` are still returned (handles and lineages filled,
        cells empty) so link traversals never silently drop records lacking optional cells."""
        raw = self.raw.plan(object_type, props)   # a generated raw type with a raw copy
        if raw is not None:
            from operating.pg.raw_cells import SeveralSources
            try:
                return self._raw_records(raw, props, include_empty)
            except SeveralSources as exc:
                self.raw.refuse(object_type, str(exc))
        return self.stored_records(object_type, props, include_empty=include_empty)

    def stored_records(self, object_type: str, props: Sequence[str], *,
                       include_empty: bool = False,
                       ids: Sequence[str] | None = None) -> dict[str, Rec]:
        """``records`` read from the stored cells (``value_cells``); ``ids``: only these
        records (read a batch at a time)."""
        if ids is not None:
            out: dict[str, Rec] = {}
            wanted = sorted(set(ids))
            for i in range(0, len(wanted), ID_BATCH):
                out.update(self._stored(object_type, props, include_empty,
                                        wanted[i:i + ID_BATCH]))
            order_cells(out.values())
            return out
        return self._stored(object_type, props, include_empty, None)

    def _stored(self, object_type: str, props: Sequence[str], include_empty: bool,
                ids: Sequence[str] | None) -> dict[str, Rec]:
        only = "" if ids is None else f" AND o.object_id IN ({_marks('oi', ids)})"
        id_binds = _binds("oi", ids or ())
        gone = self.removed(object_type) | self.hidden()
        out: dict[str, Rec] = {}
        # one copy of each repeated text (a handle on each of its cells, field paths,
        # markings, lineages, units): the largest type is ~2.2M cells
        pool: dict[Any, Any] = {}
        same = pool.setdefault
        if props:
            rows = self._rows(cells_sql(props) + only,
                              {"t": object_type, **_binds("p", props), **id_binds})
            for row in rows:
                oid = row["object_id"]
                if oid in gone:
                    continue
                handle = row["l1_handle"]
                if handle is None or handle.split("://", 1)[0] not in BUSINESS_SCHEMES:
                    continue
                rec = out.get(oid)
                if rec is None:
                    rec = out[oid] = Rec(oid, object_type, row["binding_id"] or "",
                                         row["audience_key"] or "")
                handle = same(handle, handle)
                rec.handles[handle] = same(row["vm"] or "[]", row["vm"] or "[]")
                lineage = row["lineage"]
                if lineage:
                    lineage = same(lineage, lineage)
                    rec.lineages.add(lineage)
                add_cell(rec, row, handle, lineage, same)
            order_cells(out.values())
        if not props or include_empty:
            shell_rows = self._rows(
                "SELECT o.object_id, o.binding_id, o.audience_key, v.l1_handle, v.markings AS vm, "
                "v.lineage AS lineage "
                "FROM objects o JOIN object_versions v ON v.object_id = o.object_id "
                "AND v.superseded_at IS NULL "
                "WHERE o.object_type = :t" + only,
                {"t": object_type, **id_binds})
            for row in shell_rows:
                oid = row["object_id"]
                if oid in gone:
                    continue
                handle = row["l1_handle"]
                if handle is None or handle.split("://", 1)[0] not in BUSINESS_SCHEMES:
                    continue
                rec = out.get(oid)
                if rec is None:
                    rec = out[oid] = Rec(oid, object_type, row["binding_id"] or "",
                                         row["audience_key"] or "")
                handle = same(handle, handle)
                rec.handles.setdefault(handle, same(row["vm"] or "[]", row["vm"] or "[]"))
                lineage = row["lineage"]
                if lineage:
                    rec.lineages.add(same(lineage, lineage))
        return out

    def _raw_records(self, raw: Any, props: Sequence[str], include_empty: bool
                     ) -> dict[str, Rec]:
        """``records`` of a ``Rel*`` type whose cells are made from its raw rows
        (``operating.pg.raw_cells``): the same records, handles, lineages and cells, in the
        same order, as the stored read makes from ``value_cells``. A record of the store
        whose raw row is gone has no cells (its row's values are no longer served)."""
        from ontology.project import native_key_of
        from operating.pg.raw_cells import SeveralSources, after, cell_of, citation
        object_type = raw.type
        gone = self.removed(object_type) | self.hidden()
        out: dict[str, Rec] = {}
        pool: dict[Any, Any] = {}
        same = pool.setdefault
        wanted = [raw.props[p] for p in dict.fromkeys(props) if p in raw.props]
        # the raw copy holds the source as of its refresh: a record the store recorded later
        # is newer in the store than in the copy, and keeps its stored cells
        refreshed = self.raw.refreshed(raw)
        newer: list[str] = []
        rows = self.raw.rows(raw, dict.fromkeys(p.column for p in wanted)) if wanted else {}
        # a row: its capture id (None: the copy does not say), then the columns asked
        at = {c: i + 1 for i, c in enumerate(dict.fromkeys(p.column for p in wanted))}
        shells = self._rows(
            "SELECT o.object_id, o.binding_id, o.audience_key, v.l1_handle, v.markings AS vm, "
            "v.lineage AS vl, s.lineage AS sl, s.recorded_at, s.src "
            "FROM objects o JOIN object_versions v ON v.object_id = o.object_id "
            "AND v.superseded_at IS NULL "
            "LEFT JOIN value_sources s ON s.ver = v.ver AND s.superseded_at IS NULL "
            "WHERE o.object_type = :t", {"t": object_type})
        sourced: set[tuple[str, str]] = set()
        for row in shells:
            oid = row["object_id"]
            if oid in gone:
                continue
            handle = row["l1_handle"]
            if handle is None or handle.split("://", 1)[0] not in BUSINESS_SCHEMES:
                continue
            if row["src"] is not None:
                if (oid, handle) in sourced:
                    # which of its sources held which cell only value_cells says
                    raise SeveralSources(f"{oid} has a version with several statement "
                                         "sources")
                sourced.add((oid, handle))
            vm = row["vm"] or "[]"
            cells: list[tuple[Any, tuple[Any, Any, str]]] = []
            cites = handle
            if row["src"] is not None and wanted and after(row["recorded_at"], refreshed):
                newer.append(oid)
            elif row["src"] is not None and wanted:
                key = native_key_of(oid)
                served = rows.get(key)
                if served is not None:
                    cites = citation(raw, key, served[0], handle)
                    for p in wanted:
                        got = cell_of(p, served[at[p.column]], vm)
                        if got is not None:
                            cells.append((p, got))
            rec = out.get(oid)
            if cells:
                if rec is None:
                    rec = out[oid] = Rec(oid, object_type, row["binding_id"] or "",
                                         row["audience_key"] or "")
                handle = same(handle, handle)
                rec.handles[handle] = same(vm, vm)
                if cites != handle:   # the raw row's own version, newer than the store's
                    cites = same(cites, cites)
                    rec.handles.setdefault(cites, same(vm, vm))
                else:
                    cites = handle
                lineage = row["sl"] or row["vl"]
                if lineage:
                    lineage = same(lineage, lineage)
                    rec.lineages.add(lineage)
                for p, (value, num, marks) in cells:
                    rec.cells.setdefault(same(p.name, p.name), []).append(Cell(
                        value, num, None, same("row." + p.column, "row." + p.column),
                        same(row["recorded_at"], row["recorded_at"]), same(marks, marks),
                        cites, None, None, lineage))
            if not props or include_empty:
                if rec is None:
                    rec = out[oid] = Rec(oid, object_type, row["binding_id"] or "",
                                         row["audience_key"] or "")
                handle = same(handle, handle)
                rec.handles.setdefault(handle, same(vm, vm))
                if row["vl"]:
                    rec.lineages.add(same(row["vl"], row["vl"]))
        order_cells(out.values())
        if newer:
            stored = self.stored_records(object_type, props, include_empty=include_empty,
                                         ids=newer)
            for oid in set(newer):
                out.pop(oid, None)
                if oid in stored:
                    out[oid] = stored[oid]
        self.raw.note(object_type, refreshed, len(set(newer)))
        return out

    def _rows(self, sql: str, params: Any) -> Iterable[Any]:
        """A whole-type read taken from a server-side cursor a batch at a time (bounded
        memory: never the driver's full row list beside the records made from it); a
        connection without ``stream`` (SQLite in tests) runs it whole."""
        stream = getattr(self.conn, "stream", None)
        if stream is None:
            return self.conn.execute(sql, params)
        return stream(sql, params, batch=STREAM_BATCH, read_all=True)

    def ids(self, object_type: str) -> dict[str, str]:
        """The held records of a type (no values read): id -> audience key."""
        gone = self.removed(object_type) | self.hidden()
        return {row[0]: row[1] or "" for row in self.conn.execute(
            "SELECT object_id, audience_key FROM objects WHERE object_type = :t",
            {"t": object_type}) if row[0] not in gone}

    def link_rows(self, link_types: Sequence[str], tiers: Sequence[str] | None
                  ) -> list[tuple[str, str, str, str, str]]:
        """(from, to, link markings, link type, tier) of the live links of these types at
        these tiers (None: any tier) whose evidence is all business-system handles: each
        type read once and shared by every later ask (``link_share.rows``)."""
        from operating.pg import link_share
        return link_share.rows(self, link_types, tiers)

    def keep_links(self, link_types: Any) -> None:
        """Let go of every read link type outside ``link_types`` (None: keep them all)."""
        if link_types is not None:
            for t in [t for t in self._link_cache if t not in link_types]:
                del self._link_cache[t]

    def _link_rows(self, link_types: Sequence[str], tiers: Sequence[str] | None
                   ) -> list[tuple[str, str, str, str, str]]:
        rows = self._rows(
            "SELECT l.from_object, l.to_object, l.markings, l.link_type, l.evidence_handles, "
            f"l.tier FROM links l WHERE l.link_type IN ({_marks('lt', link_types)}) "
            "AND l.superseded_at IS NULL "
            + ("" if tiers is None else f"AND l.tier IN ({_marks('ti', tiers)}) ")
            + "AND l.from_object <> l.to_object",
            {**_binds("lt", link_types), **_binds("ti", tiers or ())})
        out = []
        for row in rows:
            try:
                ev = json.loads(row["evidence_handles"] or "[]")
            except ValueError:
                continue
            if any(not isinstance(h, str) or h.split("://", 1)[0] not in BUSINESS_SCHEMES
                   for h in ev or ()):
                continue
            out.append((row["from_object"], row["to_object"], row["markings"] or "[]",
                        row["link_type"], row["tier"]))
        return out

    def identity_types(self, object_type: str) -> list[str]:
        from operating.ontology_tools_identity import identity_link_type
        return sorted(lid for lid, link in self.schema.link_types.items()
                      if link.get("from") == object_type and link.get("to") == object_type
                      and identity_link_type(link))

    def clusters(self, object_type: str, recs: Mapping[str, Rec]) -> list["Thing"]:
        """The records as real things: identity-linked held records are one. A party type
        (``PARTY_MERGE``) also merges by its declared rule (``party_merge``)."""
        parent: dict[str, str] = {oid: oid for oid in recs}
        link_marks: dict[str, set[str]] = defaultdict(set)
        rule_of: dict[str, set[str]] = defaultdict(set)
        spec = PARTY_MERGE.get(object_type)
        record_sys = (spec.record_system if spec is not None
                      else ORDER_RECORD_SYSTEM if object_type == "SalesOrder" else None)
        accounts: dict[str, set[str]] = {
            oid: ({oid} if record_sys and system_of(r.binding) == record_sys else set())
            for oid, r in recs.items()}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str, guarded: bool) -> bool:
            ra, rb = find(a), find(b)
            if ra == rb:
                return True
            if guarded and accounts[ra] and accounts[rb]:
                return False   # two system-of-record accounts: two parties
            parent[ra] = rb
            accounts[rb] |= accounts.pop(ra)
            return True
        never = set(NEVER_AUTHORITY_LINEAGES)
        id_types = self.identity_types(object_type)
        corrob_types = [lt for lt in id_types if lt in CORROBORATED_IDENTITY_LINKS]
        tiers = IDENTITY_TIERS + (
            PARTY_KEY_TIERS + (LEAD_TIER,) if spec else
            ((CORROBORATED_TIER,) if corrob_types else ())
        )
        held: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        corrob_edges: list[tuple[str, str, str]] = []
        for a, b, marks, link_type, tier in self.link_rows(id_types, tiers):
            if a not in recs or b not in recs:
                continue   # an end removed, missing or of another type: no twin
            if recs[a].lineages & never or recs[b].lineages & never:
                # Verified/reviewed structural posting identity links (e.g. Product.bc_posted_as)
                # still cluster endpoints (the staged copy is listed with the others, its
                # values in value_copies). Unverified/lead and non-posting links touching
                # NEVER_AUTHORITY_LINEAGES remain excluded.
                if not (tier in IDENTITY_TIERS and _is_structural_posting_link(link_type)):
                    continue
            if tier in IDENTITY_TIERS or spec is not None:
                held[tier].append((a, b, marks))
            elif tier == CORROBORATED_TIER and link_type in CORROBORATED_IDENTITY_LINKS:
                corrob_edges.append((a, b, marks))
        for tier in IDENTITY_TIERS:
            for a, b, marks in held[tier]:
                union(a, b, False)
                link_marks[a].add(marks)
                rule_of[a].add("identity_link")
        if corrob_edges:
            # Corroborated ERP identity links (e.g. SalesOrder.erp_order): cluster when the
            # pre-corroboration source cluster targets one unambiguous target cluster and
            # never merge two Sage records.
            pre_edges = [(find(a), a, b, marks) for a, b, marks in sorted(corrob_edges)]
            targets_by_from: dict[str, set[str]] = defaultdict(set)
            for ra, _a, b, _marks in pre_edges:
                targets_by_from[ra].add(find(b))
            for ra, a, b, marks in pre_edges:
                if len(targets_by_from[ra]) != 1:
                    continue
                if union(a, b, True):
                    link_marks[a].add(marks)
                    rule_of[a].add("erp_order")
        if spec is not None:
            party_merge(spec, recs, held, union, find, link_marks, rule_of)
        groups: dict[str, list[Rec]] = defaultdict(list)
        for oid in sorted(recs):
            groups[find(oid)].append(recs[oid])
        things = []
        # an order's FileMaker order-entry form after its other copies: it is the customer's
        # PO as it was taken in (no order number, date or value), never the order it became,
        # so it never names the row; any other thing as ``listing_key`` lists it
        form = object_type == "SalesOrder"
        for members in groups.values():
            members.sort(key=lambda r: (form and system_of(r.binding) == "filemaker",
                                        *listing_key(r)))
            marks = set().union(*(link_marks.get(r.object_id, set()) for r in members))
            rules = set().union(*(rule_of.get(r.object_id, set()) for r in members))
            things.append(Thing(members, marks, rules))
        things.sort(key=lambda t: t.rep.object_id)
        return things

    def linked(self, link_type: str, ends: Mapping[str, Any], targets: Mapping[str, Any],
               tiers: Sequence[str] = SOLID_TIERS) -> dict[str, list[tuple[str, str]]]:
        """from id -> [(to id, link markings)] of a link type at a solid tier (``tiers``),
        both ends held (in ``ends`` and ``targets``)."""
        out: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for a, b, marks, _, _t in self.link_rows([link_type], tiers):
            if a in ends and b in targets:
                out[a].append((b, marks))
        for v in out.values():
            v.sort()
        return out


@dataclass
class Thing:
    members: list[Rec]
    link_marks: set[str] = dc_field(default_factory=set)
    merged_by: set[str] = dc_field(default_factory=set)   # the merge rules that joined it
    # copies that are plumbing, not copies of their own (a BC posting of an order another
    # system issued, ``business_views_supply.issued``): listed, speaking only where no
    # other copy states a value (``shown``), as a staging copy does
    plumbing: frozenset[str] = frozenset()

    @property
    def rep(self) -> Rec:
        return self.members[0]

    def cell(self, prop: str) -> Cell | None:
        """The thing's statement of ``prop`` when its copies agree (``shown``), else None."""
        return shown(self, prop)[0]


# --------------------------------------------------------------------------- rows

class Row:
    """One view row being made: column values and where each came from."""

    def __init__(self, thing: Thing | None = None) -> None:
        self.values: dict[str, Any] = {}
        self.cites: dict[str, list[str]] = {}
        self.col_marks: dict[str, str] = {}
        self.audience: set[str] = set()
        self.marks: set[str] = set()
        self.objects: list[str] = []
        self.systems: list[str] = []
        self.members: list[Rec] = []    # the primary thing's copies (its record class)
        self.joined: list[Thing] = []   # every other thing read into it (a line's head)
        self.handle: str | None = None
        self.copies = 0
        self.fx: Any = None   # an invoice head's stated exchange rate (Rate), lines use it
        # every other record a value was read from: object id -> the handles read ("*":
        # every current version's markings; none: its audience key only, the cells'
        # markings already read); per column, records only that column was read from
        self.reads: dict[str, set[str]] = defaultdict(set)
        self.col_reads: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.col_link_marks: dict[str, set[str]] = defaultdict(set)
        # per column, records the cell NAMES without a value read from them (the org
        # chart's manager): no permission of theirs joins the column; the cell is emptied
        # when one is an excluded person's (build and ``door.exclude``, ``col_objects``)
        self.col_names: dict[str, set[str]] = {}
        # the columns whose copies state different values (left empty, ``fill``); the
        # properties listing copies and those whose copies state more than one value
        # (plain counts, ``business_views_access.count_copies``)
        self.contested: set[str] = set()
        # per contested column filled as text, every copy's text joined (``every_text``)
        # and the cells it joins (cell, record id): shown at the end of the build where the
        # view declares the column text and the builder left it empty (``joined_rows``);
        # the builder's own logic reads the column as empty
        self.joined_text: dict[str, tuple[str, tuple[tuple[Cell, str], ...]]] = {}
        self.copies_listed: tuple[str, ...] = ()
        self.copies_differ: tuple[str, ...] = ()
        # per column that holds no one copy's value because the copies it is read from
        # state different values (``fill``, ``contest``; carried by ``derive``): the
        # property and every stating cell (cell, record). Listed in ``value_disputes``
        # (``row_disputes``) so a reader states each copy's value beside the empty cell
        self.disputes: dict[str, tuple[str, tuple[tuple[Cell, Rec], ...]]] = {}
        if thing is not None:
            self.add_thing(thing, primary=True)

    def add_thing(self, thing: Thing, *, primary: bool = False) -> None:
        """Every copy's audience key and version markings; the primary thing's ids too."""
        for rec in thing.members:
            self.audience.add(rec.audience_key)
            if not primary:
                self.reads[rec.object_id]   # noqa: B018 (its audience key and id)
        self.marks |= thing.link_marks
        if not primary:
            self.joined.append(thing)
        if primary:
            self.members = list(thing.members)
            self.objects = [r.object_id for r in thing.members]
            self.systems = sorted({system_of(r.binding) for r in thing.members})
            self.copies = len(thing.members)
            self.handle = _rep_handle(thing.rep)

    def read(self, cell: Cell | None, column: str, value: Any = None, *,
             rec: Rec | None = None) -> None:
        """Column ``column`` from ``cell`` (``value``: the cell's value made typed)."""
        if cell is None:
            self.values.setdefault(column, None)
            return
        self.values[column] = cell.value if value is None else value
        self.cites[column] = [cell.handle, cell.field_path]
        if cell.marks not in ("", "[]"):
            self.col_marks[column] = cell.marks
        if rec is not None:
            self.marks.add(rec.handles.get(cell.handle, "[]"))

    def read_record(self, oid: Any, handle: str = "*", *, column: str | None = None) -> None:
        """A value of this row (of ``column`` only, when given) was read from record ``oid``
        (its ``handle``): its audience key, markings and id join the row's (the column's)
        class at build. Not a record id: the row (column) is blocked, never readable."""
        oid = oid if isinstance(oid, str) and oid else UNRESOLVED
        target = self.reads if column is None else self.col_reads[column]
        target[oid].add(handle) if handle else target[oid]

    def mark(self, column: str, marks: str | None) -> None:
        """``column`` was read (in part) from a cell holding ``marks``: they join the
        column's markings (``union_marks``: every input's, never the first one's only)."""
        got = union_marks(self.col_marks.get(column), marks)
        if got is not None:
            self.col_marks[column] = got

    def read_cell(self, column: str, cell: Cell, oid: str, *,
                  link_marks: str | None = None) -> None:
        """``column`` is computed from ``cell`` of record ``oid``, one of its inputs (a line
        of a sum): the record joins the column's class (``read_record``), the cell's
        markings the column's (``mark``) and the link it was reached by its needs."""
        self.read_record(oid, cell.handle, column=column)
        self.mark(column, cell.marks)
        if link_marks is not None:
            self.col_link_marks[column].add(link_marks or "[]")

    def inherit(self, head: "Row", columns: Iterable[tuple[str, str]] = ()) -> None:
        """A row read from ``head`` (a line from its order): everything ``head`` was read
        from joins this row; each (column, head column) copied with its cites, marks and
        the records only that column was read from."""
        self.audience |= head.audience
        self.marks |= head.marks
        for oid in head.objects:
            self.reads[oid]   # noqa: B018
        for oid, handles in head.reads.items():
            self.reads[oid] |= handles
        for col, src in columns:
            self.values[col] = head.values.get(src)
            if src in head.joined_text:
                self.joined_text[col] = head.joined_text[src]
            if src in head.cites:
                self.cites[col] = head.cites[src]
            if src in head.col_marks:
                self.col_marks[col] = head.col_marks[src]
            self.derive(col, head, src)

    def derive(self, column: str, src_row: "Row", src: str) -> None:
        """``column`` is computed from ``src_row``'s column ``src``: its column marks (joined
        to the column's own, ``mark``) and the records only it was read from carry over."""
        self.mark(column, src_row.col_marks.get(src))
        if src in src_row.disputes:   # computed from a column whose copies disagree
            self.disputes.setdefault(column, src_row.disputes[src])
        for oid, handles in src_row.col_reads.get(src, {}).items():
            self.col_reads[column][oid] |= handles
        self.col_link_marks[column] |= src_row.col_link_marks.get(src, set())

    def contest(self, column: str, thing: "Thing", prop: str,
                conv: Callable[[Any], Any] | None = None) -> bool:
        """Whether ``thing``'s copies state different values of ``prop`` (``shown``); then
        ``column``, read from it by ``pick``, holds no one copy's value and every stating
        copy is listed for it (``disputes``). For a builder that reads ``pick`` (no
        ``fill``): ``fill`` records its own."""
        _cell, _rec, contested = shown(thing, prop, conv)
        if contested:
            self.disputes.setdefault(column, (prop, tuple(stating(thing, prop))))
        return contested

    def used(self, rec: Rec, cell: Cell | None) -> None:
        if cell is not None:
            self.marks.add(rec.handles.get(cell.handle, "[]"))


def _rep_handle(rec: Rec) -> str:
    # the least-marked version's handle speaks for the record
    return sorted(rec.handles, key=lambda h: (_marks_size(rec.handles[h]), h))[0]


def staged(rec: Rec) -> bool:
    """A staging copy (a ``NEVER_AUTHORITY_LINEAGES`` lineage: a record the Portal's migration
    minted beside the system's own): plumbing, never a copy of its own."""
    return not _NEVER_AUTHORITY_SET.isdisjoint(rec.lineages)


def _states(cell: Cell) -> bool:
    value = cell.value
    return value not in (None, "") and (not isinstance(value, str) or _text(value) is not None)


def _said(cell: Cell, conv: Callable[[Any], Any] | None = None) -> Any:
    """What a cell states, as two copies are compared: the view's own reading of it
    (``conv``) when it has one, else a number by its value (800.00 is 800), a day by its
    day, any other text with runs of whitespace as one and case folded; beside its currency
    and unit (800 CAD is not 800 USD)."""
    got: Any = None
    if conv is not None:
        try:
            got = conv(cell.value)
        except Exception:  # noqa: BLE001 - compared by its text below
            got = None
    if got is None and cell.num is not None:
        got = to_decimal(cell.num)
        got = got.normalize() if got is not None else None
    if got is None and isinstance(cell.value, str) and _ISO.match(cell.value.strip()):
        got = to_date(cell.value)
    if got is None:
        got = " ".join(str(cell.value).split()).casefold()
    return (got, cell.currency or None, cell.unit or None)


def stating(thing: Thing, prop: str) -> list[tuple[Cell, Rec]]:
    """The thing's copies' cells stating ``prop`` that speak for it (``shown``): every
    stating cell, a staging or plumbing copy's only when no other copy states it."""
    cells = [(c, r) for r in thing.members for c in r.cells.get(prop, ())
             if _states(c)]
    real = [x for x in cells if not staged(x[1]) and x[1].object_id not in thing.plumbing]
    return real or cells




def every_text(use: Sequence[tuple[Cell, Rec]]) -> str | None:
    """Every distinct text the copies ``use`` state, as each states it, joined with
    ``JOIN_SEP`` in one fixed order (by system, then text): "Croda Canada / CRODA". No copy
    is chosen and none is merged into another by a sameness rule (two texts that differ
    only in case are both shown); None when no copy states a text."""
    out: list[str] = []
    for _system, text in sorted({(system_of(r.binding), t) for c, r in use
                                 if (t := _text(c.value)) is not None}):
        if text not in out:
            out.append(text)
    return JOIN_SEP.join(out) or None


def shown(thing: Thing, prop: str, conv: Callable[[Any], Any] | None = None
          ) -> tuple[Cell | None, Rec | None, bool]:
    """(cell, record, contested): the thing's one statement of ``prop`` when every copy
    stating it states the same (``_said``); contested when two state different values:
    then no cell, none picked (the column stays empty, every copy is in ``value_copies``).
    A blank (BC's encoded blank ``_x0020_``) states nothing, a stated 0 is stated; a staging copy (``staged``) or a plumbing copy
    (``Thing.plumbing``) speaks only when no other copy states it."""
    use = stating(thing, prop)
    if not use:
        return None, None, False
    if len({_said(c, conv) for c, _r in use}) > 1:
        return None, None, True
    return use[0][0], use[0][1], False


def pick(thing: Thing, prop: str) -> tuple[Cell | None, Rec | None]:
    """The thing's statement of ``prop`` (``shown``): (None, None) when no copy states it or
    its copies state different values."""
    cell, rec, _contested = shown(thing, prop)
    return cell, rec


def fill(row: Row, thing: Thing, column: str, prop: str,
         conv: Callable[[Any], Any] | None = None, *, settle: bool = True) -> Any:
    """``column`` from ``prop`` (``shown``). Contested: the builder reads the column as
    empty (None is returned) and, ``settle`` (the default), no later fill of it (another
    property tried when this one states nothing) gives it a value; ``name_linked`` neither
    settles nor heeds a settled column (as it always read: a linked record's code may still
    come from its agreed ``erp_code``, a certificate's supplier from its link). A column
    filled as text (no ``conv``) that the builder leaves empty then shows every copy's text
    joined (``every_text``) once the row is built, where its view declares it text
    (``joined_rows``): a name, code or status keeps every system's label. A number, day,
    flag or currency (``conv``), or a value every copy states as a number (the store's
    numeric kinds), stays empty: joined it would break a sum or compare. Either
    way every copy is in ``value_copies`` and, for this column, in ``value_disputes``
    (``row_disputes``: an empty cell is never a silent blank); a joined text's column is
    read from every copy it joins (their records and markings join the column's class)."""
    if settle and column in row.contested:
        return None
    cell, rec, contested = shown(thing, prop, conv)
    if contested:
        if settle:
            row.contested.add(column)
        row.values[column] = None
        row.disputes.setdefault(column, (prop, tuple(stating(thing, prop))))
        use = stating(thing, prop) if conv is None else []
        # numbers the store holds as numbers (every copy's value of a numeric kind,
        # ``Cell.num``) stay empty like a ``conv`` column: a joined "6.10 / 6.20" pH
        # would break a cast, a compare or a sum
        if use and column not in row.joined_text and any(c.num is None for c, _r in use):
            text = every_text(use)
            if text is not None:
                row.joined_text[column] = (text, tuple((c, r.object_id) for c, r in use))
        return None
    value = None
    if cell is not None:
        value = conv(cell.value) if conv else _text(cell.value)
        if value is None:
            cell = None
    row.read(cell, column, value, rec=rec)
    return value


COPIES_COL = "value_copies"
MARKED_COPIES_COL = "value_copies_marked"
COPIES_DOC = ("every copy's statement of each property two or more statements of the row's own "
              "copies give: {property: [{system, binding, handle, field, value, captured_at, "
              "lineage, currency, unit}, ...]} (lineage, currency and unit when stated; "
              "captured_at: when the store recorded the statement), the copies listed by "
              "record id, a staging copy last. A column shows a value only when every copy "
              "stating it states the same; where they differ a text column shows every "
              "copy's text joined with ' / ' in a fixed order (by system, then text: "
              "'Croda Canada / CRODA', not a value of its own: match a code on any copy's "
              "here), a number, date, flag or currency column is empty; the copies are "
              "here: read them all, and value_disputes names each such column with its "
              "copies. A copy whose cell or record carries a marking "
              "is in value_copies_marked instead. NULL when no property has two statements")
MARKED_COPIES_DOC = ("the copies of value_copies whose cell or record carries a marking "
                     "(finance, purchasing prices, ...): same shape, shown only to a reader "
                     "holding those markings")


DISPUTES_COL = "value_disputes"
MARKED_DISPUTES_COL = "value_disputes_marked"
DISPUTES_DOC = ("each column of this row that holds no one copy's value because the copies "
                "it is read from state different values, with every copy's statement: "
                "{column: [{system, binding, handle, field, property, value, captured_at, "
                "lineage, currency, unit}, ...]} (a column computed from such a column, "
                "on_hold from quality_status, lists the copies it was computed from). The "
                "column is then NULL (a number, date, flag or currency: never one copy's "
                "value, never a sum of them) or every copy's text joined (a text column): "
                "read the values here and say each with its system, e.g. 'Portal: On-Hold; "
                "FileMaker: Released'; count such a row apart in a sum or a filter, never "
                "under one copy's value. A copy whose cell or record carries a marking is in "
                "value_disputes_marked instead. NULL when no column is disputed")
MARKED_DISPUTES_DOC = ("the copies of value_disputes whose cell or record carries a marking "
                       "(finance, purchasing prices, ...): same shape, shown only to a reader "
                       "holding those markings")


def _plain(value: Any) -> Any:
    return value if isinstance(value, (str, int, float, bool)) or value is None else str(value)


def _unmarked(marks: str | None) -> bool:
    return marks in (None, "", "[]")


def _copy_entry(rec: Rec, c: Cell) -> dict[str, Any]:
    """One copy's statement as ``value_copies`` and ``value_disputes`` list it."""
    entry = {"system": system_of(rec.binding), "binding": rec.binding,
             "handle": c.handle, "field": c.field_path, "value": _plain(c.value),
             "captured_at": _plain(c.recorded_at)}
    for key, val in (("lineage", c.lineage), ("currency", c.currency), ("unit", c.unit)):
        if val:
            entry[key] = val
    return entry


def _open_copy(rec: Rec, c: Cell) -> bool:
    """No marking on the cell or its record version: listed in the plain column."""
    return _unmarked(c.marks) and _unmarked(rec.handles.get(c.handle))


def _json(got: dict[str, Any]) -> str | None:
    return json.dumps(got, ensure_ascii=False, sort_keys=True) if got else None


def row_disputes(row: Row, columns: Iterable[str]) -> tuple[str | None, str | None]:
    """The row's ``value_disputes`` and ``value_disputes_marked`` (``DISPUTES_DOC``) as JSON
    text: each of the view's ``columns`` the builder recorded as disputed (``Row.disputes``)
    that holds no one copy's value now (NULL, or every copy's text joined), with every
    stating copy. A column a later read gave a value is not listed. Like ``row_copies`` an
    unmarked copy goes in the first, a marked one in the second, each joining only that
    column's class: a reader without a marking loses only the copies carrying it."""
    plain: dict[str, list[dict[str, Any]]] = {}
    marked: dict[str, list[dict[str, Any]]] = {}
    own = frozenset(columns)
    for column, (prop, use) in sorted(row.disputes.items()):
        if column not in own:
            continue
        have = row.values.get(column)
        joined = row.joined_text.get(column)
        if have is not None and (joined is None or have != joined[0]):
            continue
        for c, rec in use:
            open_ = _open_copy(rec, c)
            entry = _copy_entry(rec, c)
            entry["property"] = prop
            (plain if open_ else marked).setdefault(column, []).append(entry)
            row.read_cell(DISPUTES_COL if open_ else MARKED_DISPUTES_COL, c, rec.object_id)
    return _json(plain), _json(marked)


def disputes_rows(fn: Callable, columns: Iterable[str]) -> Callable:
    """``fn``'s rows, each with its ``value_disputes`` and ``value_disputes_marked``
    (``row_disputes`` over the view's ``columns``). Runs last of the row steps, after the
    joined texts are in place."""
    import functools
    cols = tuple(columns)

    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        for row in fn(rd, as_of):
            row.values[DISPUTES_COL], row.values[MARKED_DISPUTES_COL] = row_disputes(row, cols)
            yield row
    return rows


def row_copies(row: Row) -> tuple[str | None, str | None]:
    """The row's ``value_copies`` and ``value_copies_marked`` (``COPIES_DOC``) as JSON text:
    for each property its own copies (``Row.members``; a joined record's copies are on its
    own row) state two or more times, every stating cell raw as the source states it. A cell
    with no marking on it or its record version is listed in the first, any other in the
    second, and each joins only that column's class (``Row.read_cell``): a reader without a
    marking loses only the copies carrying it."""
    plain: dict[str, list[dict[str, Any]]] = {}
    marked: dict[str, list[dict[str, Any]]] = {}
    listed, differ = [], []
    for prop in sorted({p for rec in row.members for p in rec.cells}):
        stated = [(rec, c) for rec in row.members for c in rec.cells.get(prop, ())
                  if _states(c)]
        if len(stated) < 2:
            continue
        for rec, c in stated:
            open_ = _open_copy(rec, c)
            (plain if open_ else marked).setdefault(prop, []).append(_copy_entry(rec, c))
            row.read_cell(COPIES_COL if open_ else MARKED_COPIES_COL, c, rec.object_id)
        listed.append(prop)
        if len({_said(c) for _r, c in stated}) > 1:
            differ.append(prop)
    row.copies_listed, row.copies_differ = tuple(listed), tuple(differ)
    return _json(plain), _json(marked)


def copies_rows(fn: Callable) -> Callable:
    """``fn``'s rows, each with its ``value_copies`` and ``value_copies_marked``."""
    import functools

    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        for row in fn(rd, as_of):
            row.values[COPIES_COL], row.values[MARKED_COPIES_COL] = row_copies(row)
            yield row
    return rows


def joined_rows(fn: Callable, text_cols: Iterable[str]) -> Callable:
    """``fn``'s rows, each contested column filled as text (``fill``) showing every copy's
    text joined (``Row.joined_text``) where ``text_cols`` (the view's text columns) holds
    it and the builder left it empty. Runs after the record class is set, so a class rule
    reads the column as the builder did."""
    import functools
    text = frozenset(text_cols)

    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        for row in fn(rd, as_of):
            for column, (joined, cells) in row.joined_text.items():
                if column in text and row.values.get(column) is None:
                    row.values[column] = joined
                    for cell, oid in cells:
                        row.read_cell(column, cell, oid)
            yield row
    return rows


def numbers_copy(line: Rec, twins: Sequence[tuple[Rec, str]],
                 prop: str = "ordered_quantity") -> tuple[Rec, str] | None:
    """The record a line's numbers (quantities, unit, price, total) are read from when they
    are not its own: ``line`` is a migrated copy (its ``prop`` cell copied by a migration,
    ``source_precedence.ORIGIN``) stating ``prop`` empty or 0, and exactly one of ``twins``
    (the same line in the order's other copies: (record, link markings)) is the origin
    system's own line stating a real ``prop``. The migration's empty or 0 never overrides the
    system of record's value (Portal PO4344's migrated line read 0 ordered / 0.00 where
    FileMaker's line holds 2 at 1,387.50). The numbers are read as one group from one copy
    (a quantity beside another copy's unit or price would mix two systems' units); None: the
    line's own numbers stand (not a migrated copy, a real value, or no single origin line)."""
    from operating.source_precedence import ORIGIN
    cell = line.cell(prop)
    lineages = {cell.lineage} if cell is not None and cell.lineage else line.lineages
    origins = {ORIGIN.get(x) for x in lineages}
    if len(origins) != 1 or None in origins:
        return None   # not (only) a migration's copy: its own value stands
    if cell is not None and to_decimal(cell.num if cell.num is not None else cell.value):
        return None   # a real value of its own
    origin = origins.pop()
    found = [(rec, marks) for rec, marks in twins if origin in rec.lineages and (
        (c := rec.cell(prop)) is not None and to_decimal(c.num if c.num is not None else c.value))]
    return found[0] if len(found) == 1 else None


CATEGORY_DOC = ("the item's category as its copies state it, every copy's joined with ' / ' "
                "where they differ: Sage's "
                "item master codes are product lines (PLABEL, LIQUID, VCARE; no Sage category "
                "table is captured, so the code stands), BC's item category a different, "
                "coarser list (PACK, FG, DIST, RAW); every copy's is in value_copies")


def fill_category(row: Row, thing: Thing, column: str = "category") -> str | None:
    """``column`` from the item's category (``CATEGORY_DOC``)."""
    return fill(row, thing, column, "item_category")


# FileMaker writes a raw material's hint (its trade or common name) after the item's name:
# "Cetyl Alcohol Hint: Cetyl Alcohol" (live 12-05: 1 in 4 raw-material names). The name is
# what is before it; the hint is its own field.
_HINT = re.compile(r"\s+Hint:\s*(.*?)\s*$")


def name_and_hint(text: str | None) -> tuple[str | None, str | None]:
    """An item name without FileMaker's trailing "Hint: ...", and that hint (None: none)."""
    if not text:
        return text, None
    found = _HINT.search(text)
    if found is None or found.start() == 0:
        return text, None
    return text[:found.start()], (found.group(1) or None)


def fill_item_name(row: "Row", thing: "Thing", column: str = "name",
                   hint_column: str | None = None) -> str | None:
    """``column`` from the item's name without its hint (``name_and_hint``); the hint into
    ``hint_column`` when given. Both cite the name's cell."""
    full = fill(row, thing, column, "name")
    name, hint = name_and_hint(full)
    row.values[column] = name
    if hint_column is not None:
        row.values[hint_column] = hint
        if hint is not None and column in row.cites:
            row.cites[hint_column] = row.cites[column]
            row.derive(hint_column, row, column)
    return name


# --------------------------------------------------------------------------- views

@dataclass
class Col:
    name: str
    kind: str   # text | money | numeric | date | integer | boolean | currency
    doc: str


@dataclass
class View:
    name: str
    doc: str
    cols: list[Col]
    build: Callable[["Reader", dt.date], Iterable[Row]]
    reads: tuple[str, ...]
    memos: tuple[str, ...] = ()
    # a table built set-based in Postgres with its own read rule (``business_comms``):
    # fill(write, table, as_of) writes the made, empty table, returns the marks it read to
    fill: Callable[[Any, str, dt.date], Mapping[str, Any]] | None = None
    internal: tuple[tuple[str, str], ...] = ()   # its hidden columns (name, SQL type)
    # one row per record of its first read type (``generic_records.covered_types``: that
    # type is then left out of ``records``); False for a view of a few of them (``staff``:
    # 165 of 45,882 Person records)
    covers: bool = True
    # False: a table only a search reads (``business_comms.FILES``: its rows are each
    # re-gated by the item gate after the statement), never offered to a reader's queries:
    # left out of the dictionary, ``describe`` and the catalog (``listed``)
    listed: bool = True
    # the declared version of what the view's rows are (speed specs P4): bumped by hand when
    # its output can change; the print hashes it, never the code's text
    version: int = 1
    # False for a view that reads no ontology links (e.g. ``staff``): link-only change_feed
    # rows (``kind = 'l'``) on its read types do not dirty it
    reads_links: bool = True
    # True for a business record view: every row carries the one record class
    # (``CLASS_COLS``, ``classify``), and the named test lists are part of its print
    classed: bool = False
    # why a view holds no record class (``view``: a view is classed unless it says why)
    unclassed: str = ""
    # the columns the test rules read of a row its builder did not classify (its own numbers
    # and name; its customer's or supplier's name): ``record_class.default_rule``
    labels: tuple[str, ...] = ()
    parties: tuple[str, ...] = ()
    # a line view's head view: a line's copies' system is its head's (``classed_rows``)
    head: str | None = None
    # (basis column, the value columns it vouches for): a row never says 'stated' beside a
    # NULL value (``business_views_contract.stated_rows``, contract C5)
    stated: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # the columns one row is complete and unique on (contract C1: ``grain_of``, measured)
    grain: tuple[str, ...] = ()
    master: tuple[str, ...] = ()   # key columns of a master record view (``real_use``)

    def __post_init__(self) -> None:
        if self.fill is not None and not self.classed and not self.unclassed:
            self.unclassed = FILL_UNCLASSED

    def col(self, name: str) -> Col | None:
        return next((c for c in self.cols if c.name == name), None)


VIEWS: dict[str, View] = {}
# a table built set-based by its own module (``View.fill``: the communications tables) holds
# messages, meetings and files, never a business record: no record class
FILL_UNCLASSED = ("a communications table (mail, Teams, meetings, files): its rows are "
                  "messages and documents, never a business record, each under its own door")


# every curated view's last column: which systems hold a copy of the row (``Row.systems``,
# the same list the row's lineage keeps), so "in BC", "in FileMaker" is a filter
SYSTEMS_COL = "source_systems"
SYSTEMS_DOC = ("the systems holding a copy of this row, sorted and comma separated: bc "
               "(Business Central), filemaker, portal (the Portal app), sage; e.g. "
               "'bc,filemaker,portal' (one system's rows: source_systems LIKE '%bc%'); the "
               "row's other columns are the joined thing's. 'bc,portal' is held in Business "
               "Central and the Portal")


# Each system's own statement of a property, side by side (owner 12-08 and 12-10: a view
# carries the source systems' values with the system named, never a choice between them, a
# ranking of the systems or one system's word mapped onto another's). Which systems hold a
# copy of the row at all is ``source_systems``.
SYSTEM_LABELS = {"portal": "the Portal", "filemaker": "FileMaker", "sage": "Sage",
                 "bc": "Business Central"}


@dataclass(frozen=True)
class Stated:
    """A column per system: ``<system>_<column>``, read from ``props[system]`` of that
    system's copies only."""
    column: str
    kind: str                    # text | money | date | numeric
    props: Mapping[str, str]     # system -> the property its copies state it in
    doc: str                     # what the value is, said after the system's name


def stated_cols(specs: Sequence[Stated]) -> list[tuple[str, str, str]]:
    """The view columns of ``specs`` (``fill_stated``), each documented with its system."""
    return [(f"{system}_{spec.column}", spec.kind,
             f"{SYSTEM_LABELS[system]}'s {spec.doc}, exactly as {SYSTEM_LABELS[system]} "
             f"states it (property {prop}); NULL when no {SYSTEM_LABELS[system]} copy of "
             "this row states it (source_systems says which systems hold a copy). Never "
             "another system's value")
            for spec in specs for system, prop in spec.props.items()]


def fill_stated(row: Row, thing: Thing, specs: Sequence[Stated]) -> None:
    """Each ``Stated`` column from its own system's copies of ``thing`` only (``fill`` /
    ``money_of`` over them: their cites, markings and, where two copies of one system
    differ, ``value_disputes``); a system holding no copy leaves its columns NULL."""
    own: dict[str, list[Rec]] = defaultdict(list)
    for rec in thing.members:
        own[system_of(rec.binding)].append(rec)
    for spec in specs:
        if spec.kind not in ("text", "money", "date", "numeric"):
            raise ValueError(f"Stated {spec.column}: kind {spec.kind!r} is not read")
        for system, prop in spec.props.items():
            column = f"{system}_{spec.column}"
            if not own.get(system):
                row.values[column] = None
                if spec.kind == "money":
                    row.values[column + "_currency"] = None
                continue
            part = Thing(own[system], thing.link_marks, thing.merged_by, thing.plumbing)
            if spec.kind == "money":
                money_of(row, part, column, prop)
            elif spec.kind == "date":
                fill(row, part, column, prop, to_date)
            elif spec.kind == "numeric":
                fill(row, part, column, prop, to_decimal)
            else:
                fill(row, part, column, prop)


def view(name: str, doc: str, cols: Sequence[tuple[str, str, str]], reads: Sequence[str],
         memos: Sequence[str] = (), covers: bool = True,
         version: int = 1, reads_links: bool = True,
         classed: bool = True, unclassed: str = "", labels: Sequence[str] | None = None,
         parties: Sequence[str] | None = None, head: str | None = None,
         stated: Mapping[str, Sequence[str]] | None = None,
         grain: Sequence[str] | None = None, master: Sequence[str] = ()
         ) -> Callable[[Callable], Callable]:
    """Register a view. Every view is a business record view (contract C3): its rows carry
    the record class columns (``CLASS_COLS``, added before ``source_systems``), set by its
    builder (``classify``, or copied from a head row) or else by the default rule
    (``record_class.classed_rows``: the row's copies' system, its ``labels`` and
    ``parties`` columns; a line view's ``head`` view's copies), unless the view says why
    its rows are no business record (``unclassed``); ``classed=False`` without that reason
    is refused. ``stated``: {basis column: the value columns it vouches for}; a row whose
    basis says 'stated' beside a NULL value has its basis emptied and said (contract C5).
    ``grain``: the columns one row is complete and unique on, required (contract C1).
    ``master``: a master record's keys; BC-only is pilot only unused (``real_use``)."""
    if not classed and not unclassed:
        raise ValueError(f"view {name}: a view holds the record class unless it says why "
                         "(unclassed='<why its rows are no business record>')")
    classed = not unclassed
    rule = default_rule([c[0] for c in cols], numbers=NUMBER_COLS,
                        party_view=bool(reads) and reads[0] in PARTY_MERGE, child=bool(head))

    def wrap(fn: Callable) -> Callable:
        made: list[Col] = []
        for cname, kind, cdoc in (*cols, *(CLASS_COLS if classed else ())):
            made.append(Col(cname, kind, cdoc))
            if kind == "money":
                made.append(Col(cname + "_currency", "currency",
                                f"ISO currency of {cname}; sums never mix currencies"))
        if classed:   # a business record view: every copy's statements beside its columns
            made.append(Col(COPIES_COL, "jsonb", COPIES_DOC))
            made.append(Col(MARKED_COPIES_COL, "jsonb", MARKED_COPIES_DOC))
            made.append(Col(DISPUTES_COL, "jsonb", DISPUTES_DOC))
            made.append(Col(MARKED_DISPUTES_COL, "jsonb", MARKED_DISPUTES_DOC))
        made.append(Col(SYSTEMS_COL, "text", SYSTEMS_DOC))
        own = {c.name for c in made}
        vouched = tuple((b, tuple(cs)) for b, cs in (stated or {}).items())
        unknown = [c for b, cs in vouched for c in (b, *cs) if c not in own]
        if unknown:
            raise ValueError(f"view {name}: stated names no column {unknown}")
        build = classed_rows(name, copies_rows(fn)) if classed else fn
        if classed:   # contested text columns show every copy's text (``fill``)
            build = joined_rows(build, (c.name for c in made if c.kind == "text"))
            # then every column holding no one copy's value lists the copies (``fill``)
            build = disputes_rows(build, (c.name for c in made))
        money_cols = tuple(c.name for c in made if c.kind == "money")
        build = contract_rows(name, build, vouched, money_cols)
        VIEWS[name] = View(name, doc, made, build, tuple(reads), tuple(memos), covers=covers,
                           version=version, reads_links=reads_links, classed=classed,
                           unclassed=unclassed,
                           labels=tuple(rule[0] if labels is None else labels),
                           parties=tuple(rule[1] if parties is None else parties), head=head,
                           stated=vouched, grain=grain_of(name, own, grain),
                           master=tuple(master))
        return build
    return wrap




def aging_bucket(due: dt.date | None, as_of: dt.date) -> tuple[int | None, str | None]:
    if due is None:
        return None, None
    days = (as_of - due).days
    if days <= 0:
        return days, "current"
    if days <= 30:
        return days, "1-30"
    if days <= 60:
        return days, "31-60"
    if days <= 90:
        return days, "61-90"
    return days, "over 90"


CUSTOMER_PROPS = ("name", "erp_code", "code", "currency", "email", "bc_email",
                  "bc_phone_number", "contact_person", "salesperson_code",
                  "sage_salesperson_code", "business_line", "bc_credit_limit", "bc_blocked")


@view("customers", "Every customer once: its Portal, Sage, BC (each company) and FileMaker "
      "copies joined by identity links and the party merge rule (merged_by says which); "
      "a chain's store accounts stay separate customers under one chain.",
      [("name", "text", "customer name"),
       ("customer_code", "text", "the customer's ERP code (erp_code, else code) when its "
        "copies state the same; where they differ every copy's code joined with ' / ' (codes "
        "and value_copies list each)"),
       ("codes", "text", "every copy's code as 'system:code' (Customer erp_code, else "
        "code, per copy), comma separated: any system's code finds the customer"),
       ("merged_by", "text", MERGE_RULES_DOC),
       ("currency", "text", "the customer's billing currency when its copies state the "
        "same; empty where they differ (the Sage account's, the one its invoices and "
        "balances are booked on, is in value_copies with the others)"),
       ("email", "text", "main email"), ("phone", "text", "main phone"),
       ("contact_person", "text", "main contact"),
       ("salesperson", "text", "salesperson code"),
       ("business_line", "text", "business line"),
       ("credit_limit", "money", "credit limit (BC bc_credit_limit, in that BC copy's "
        "own currency); NULL when no copy states one (BC's 0 is no limit set, never a "
        "limit of 0)"),
       ("blocked", "text", "BC blocked flag, when set"),
       ("chain", "text", "the chain or parent account (Sage national account, else the "
        "bill-to customer): one chain's store accounts share it"),
       ("chain_code", "text", "the chain's code"),
       ("chain_basis", "text", "national_account, bill_to or name_prefix (store accounts "
        "named '<chain> - <store>', at least 3 of them)"),
       ("party_handles", "list", party_keys.HANDLES_DOC.format(kind="customer"))],
      reads=("Customer", NATIONAL_TYPE), memos=("customers", "chains"), version=9,
      grain=("customer_code",), master=("customer_code", "party_handles"))
def _customers(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    chains = customer_chains(rd)
    _r, things = customer_things(rd)
    rows = []
    for thing in unique_things(things):
        row = customer_row(thing)
        add_chain(row, thing, chains, "chain")
        chain = chains.get(thing.rep.object_id)
        row.values["chain_code"] = chain.code if chain and chain.name else None
        row.values["chain_basis"] = chain.basis if chain and chain.name else None
        rows.append(row)
    party_keys.fill(rows)
    yield from rows


def unique_things(things: Mapping[str, Thing]) -> list[Thing]:
    """Each real thing of a record id -> thing map once, by its representative id."""
    return sorted({id(t): t for t in things.values()}.values(), key=lambda t: t.rep.object_id)


def party_codes(row: Row, thing: Thing, column: str, props: Sequence[str]) -> None:
    """``column``: every copy's code as 'system:code' ('sage:AQUIS12, bc:AQUIS12, ...'),
    so a code of any system finds the party."""
    seen: list[str] = []
    for rec in thing.members:
        for prop in props:
            cell = rec.cell(prop)
            text = _text(cell.value) if cell is not None else None
            if text:
                got = f"{system_of(rec.binding)}:{text}"
                if got not in seen:
                    seen.append(got)
                    row.used(rec, cell)
                break
    row.values[column] = ", ".join(sorted(seen)) or None


def customer_row(thing: Thing) -> Row:
    row = Row(thing)
    fill(row, thing, "name", "name")
    code = fill(row, thing, "customer_code", "erp_code")
    if code is None:
        fill(row, thing, "customer_code", "code")
    party_codes(row, thing, "codes", PARTY_MERGE["Customer"].code_props)
    row.values["merged_by"] = ", ".join(sorted(thing.merged_by)) or None
    fill(row, thing, "currency", "currency", to_currency)
    if fill(row, thing, "email", "email") is None:
        fill(row, thing, "email", "bc_email")
    fill(row, thing, "phone", "bc_phone_number")
    fill(row, thing, "contact_person", "contact_person")
    if fill(row, thing, "salesperson", "salesperson_code") is None:
        fill(row, thing, "salesperson", "sage_salesperson_code")
    fill(row, thing, "business_line", "business_line")
    money_of(row, thing, "credit_limit", "bc_credit_limit")
    fill(row, thing, "blocked", "bc_blocked")
    return row


AR_OPEN = "RelSageArOpenDocument"
AR_PROPS = ("idinvc", "idcust", "trxtypetxt", "trxtypeid", "dateinvc", "datedue",
            "amtduetc", "amtinvctc", "codecurn", "swpaid", "idordernbr", "idorder", "idcustpo",
            "amttaxtc", "amtinvchc")
AR_HISTORY_PROPS = AR_PROPS + ("datepaid",)
# Sage AR document types (trxtypetxt): 1 invoice, 2 debit note, 3 credit note, 4 interest,
# 5 unapplied cash, 10 prepayment, 11 receipt
SAGE_AR_DOC = {"1": "invoice", "2": "debit note", "3": "credit note", "4": "interest",
               "5": "unapplied cash", "10": "prepayment", "11": "receipt"}


def ar_open_docs(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing],
                                      dict[str, Any], dict[str, list[tuple[str, str]]]]:
    """All held Sage AR documents, customer things, chains and AR->Customer links,
    memoised under ``'ar_open'`` so ``customer_balances`` and ``receivable_documents``
    scan ``RelSageArOpenDocument`` once when co-located."""
    def make() -> tuple[dict[str, Rec], dict[str, Thing],
                        dict[str, Any], dict[str, list[tuple[str, str]]]]:
        docs = rd.records(AR_OPEN, AR_HISTORY_PROPS)
        customers, things = customer_things(rd)
        chains = customer_chains(rd)
        owner = rd.linked(f"{AR_OPEN}.customer", docs, customers)
        return docs, things, chains, owner
    return rd.memo("ar_open", make)


def doc_type_doc(kinds: Mapping[str, str], money: str) -> str:
    """The ``document_type`` column's description: every kind the source's own type field
    (Sage ``txttrxtype``) names, and how a count of bills reads it."""
    return (f"the document's kind by Sage's own type (txttrxtype): {', '.join(kinds.values())}"
            f"; other: a type Sage names that is none of these. A count or total of invoices "
            f"(bills) is document_type = 'invoice'; {money} are not invoices")


@view("customer_balances", "What customers owe now: every open (unpaid) Sage AR document "
      "with its remaining balance, aged by due date, in its own currency. Business "
      "Central's aged receivables are not in this view.",
      [("customer", "text", "customer name (the linked customer)"),
       ("customer_code", "text", "Sage customer code"),
       ("document_number", "text", "invoice / credit note / receipt number"),
       ("document_type", "text", doc_type_doc(SAGE_AR_DOC, "receipts, prepayments, "
                                              "unapplied cash and credit notes")),
       ("document_date", "date", "document date"),
       ("due_date", "date", "due date"),
       ("amount_due", "money", "remaining balance, Sage amtduetc in codecurn (negative for "
        "credits and receipts); only documents Sage marks unpaid (swpaid 0)"),
       ("original_amount", "money", "document amount (Sage amtinvctc)"),
       ("days_overdue", "integer", "as_of - due_date in days (Sage datedue); 0 or less: "
        "not yet due. Overdue = owed and past due: amount_due > 0 and days_overdue > 0; a "
        "credit, receipt or prepayment (amount_due < 0) is never overdue whatever its date "
        "(net it in only when a net balance is asked for)"),
       ("aging_bucket", "text", "days_overdue in buckets: current (0 or less), 1-30, "
        "31-60, 61-90, over 90"),
       ("order_number", "text", "the sales order it bills, when stated"),
       ("customer_po", "text", "customer PO, when stated"),
       ("as_of", "date", "the day the aging was computed"), CHAIN_COL,
       handle_col("customer", f"the document's {AR_OPEN}.customer link")],
      reads=(AR_OPEN, "Customer"), memos=("customers", "chains", "ar_open"),
      covers=False, version=5, classed=True,
      grain=("customer_code", "document_number", "document_type"))   # the open documents only: every AR document stays in records
def _customer_balances(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    docs, things, chains, owner = ar_open_docs(rd)
    for oid in sorted(docs):
        rec = docs[oid]
        paid = rec.cell("swpaid")
        if paid is None or (_text(paid.value) or "") != "0":
            continue   # paid (or no paid flag stated): not open
        thing = Thing([rec])
        row = Row(thing)
        row.used(rec, paid)
        fill(row, thing, "customer_code", "idcust")
        fill(row, thing, "document_number", "idinvc")
        kind, krec = pick(thing, "trxtypetxt")
        row.read(kind, "document_type", SAGE_AR_DOC.get((_text(kind.value) or ""), "other")
                 if kind else None, rec=krec)
        fill(row, thing, "document_date", "dateinvc", to_date)
        due = fill(row, thing, "due_date", "datedue", to_date)
        cur = pick(thing, "codecurn")
        cell, crec = pick(thing, "amtduetc")
        if cell is None:
            cell, crec = rec.cell("amtduetc"), rec   # a zero balance is a value
        money(row, "amount_due", cell, crec, cur)
        money(row, "original_amount", *pick(thing, "amtinvctc"), cur)
        days, bucket = aging_bucket(due, as_of)
        row.values["days_overdue"], row.values["aging_bucket"] = days, bucket
        for col in ("days_overdue", "aging_bucket"):
            row.derive(col, row, "due_date")
        row.values["as_of"] = as_of
        if fill(row, thing, "order_number", "idordernbr") is None:
            fill(row, thing, "order_number", "idorder")
        fill(row, thing, "customer_po", "idcustpo")
        add_chain(row, customer_link(row, thing, owner, things, ORDER_RECORD_SYSTEM), chains)
        classify(row, rd, pilot=bc_only(thing.members),
                 labels=("document_number", "order_number", "customer_po"), parties=("customer",))
        yield row


def name_linked(row: Row, ends: Sequence[tuple[str, str]], things: Mapping[str, Thing],
                column: str, prop: str = "name",
                of_record: Sequence[tuple[str, str]] = ()) -> Thing | None:
    """``column`` from the one real thing ``ends`` (``(id, link markings)``) link to: its
    copies' audience keys and the links' markings are read into the row. Two different
    things: the one the system-of-record copies' links (``of_record``, a subset of
    ``ends``) reach, when they reach exactly one (the system of record speaks for the
    record: a Portal copy linked to an unmerged FileMaker customer does not unstate the
    Sage order's customer); else, or none, unstated."""
    held = [(c, marks) for c, marks in ends if c in things]
    if len({things[c].rep.object_id for c, _ in held}) > 1:
        held = [(c, marks) for c, marks in of_record if c in things]
    if len({things[c].rep.object_id for c, _ in held}) != 1:
        row.values[column] = None
        return None
    for _c, marks in held:
        row.marks.add(marks)
    thing = things[held[0][0]]
    row.add_thing(thing)
    fill(row, thing, column, prop, settle=False)
    return thing


def party_handle(row: Row, party: str, thing: Thing | None) -> Thing | None:
    """``<party>_handle``: the view row key of ``thing`` (the one real party a link
    reached, ``name_linked``'s result), the same key the party's own view writes."""
    row.values[f"{party}_handle"] = _rep_handle(thing.rep) if thing is not None else None
    return thing


def code_from_party(row: Row, column: str, thing: Thing | None,
                    props: Sequence[str]) -> None:
    """``column`` from the linked party's own code (``fill``: empty where its copies differ)
    when the record itself states none (Sage orders and invoices carry no customer code)."""
    if thing is None or row.values.get(column) is not None:
        return
    for prop in props:
        if fill(row, thing, column, prop) is not None:
            return


def customer_link(row: Row, thing: Thing, links: Mapping[str, Sequence[tuple[str, str]]],
                  things: Mapping[str, Thing], system: str) -> Thing | None:
    """The row's customer (name, handle) from the customer links (``links``: record id ->
    ends) of the record's copies; on a conflict, its ``system`` (of record) copies' links."""
    ends = [e for r in thing.members for e in links.get(r.object_id, ())]
    mine = [e for r in thing.members if system_of(r.binding) == system
            for e in links.get(r.object_id, ())]
    return party_handle(row, "customer", name_linked(row, ends, things, "customer",
                                                     of_record=mine))


def customer_things(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing]]:
    """The held customers and, per customer record, its real customer (memoised; the
    customers view reads the same things, so a row's customer_handle is its handle)."""
    def make() -> tuple[dict[str, Rec], dict[str, Thing]]:
        recs = rd.records("Customer", CUSTOMER_PROPS)
        return recs, {r.object_id: t for t in rd.clusters("Customer", recs) for r in t.members}
    return rd.memo("customers", make)


# A customer's chain: the Sage national account its accounts are grouped under (store
# accounts of one chain: "TAKE 5 -Waverly", "TAKE 5 -Summerville"), else the customer its
# account is billed to; a bill-to customer heads its own chain. Links only, never a name.


@dataclass
class Chain:
    name: str | None
    code: str | None
    basis: str
    cell: Cell | None
    rec: Rec | None
    audience: set[str]
    marks: set[str]
    ids: set[str] = dc_field(default_factory=set)   # every record its name was read from


def customer_chains(rd: Reader) -> dict[str, Chain]:
    """Customer cluster representative id -> its chain (memoised)."""
    return rd.memo("chains", lambda: _customer_chains(rd))


def _customer_chains(rd: Reader) -> dict[str, Chain]:
    recs, things = customer_things(rd)
    nats = rd.records(NATIONAL_TYPE, ("nameacct", "idnatacct"))
    national = rd.linked(NATIONAL, recs, nats, NATIONAL_TIERS)
    bill_to = rd.linked(BILL_TO, recs, recs)
    tops = {t.rep.object_id: t for t in things.values()}
    heads: set[str] = set()
    out: dict[str, Chain] = {}
    for top, thing in tops.items():
        ids = [r.object_id for r in thing.members]
        ends = [e for i in ids for e in national.get(i, ())]
        if len({n for n, _ in ends}) == 1:
            nat = nats[ends[0][0]]
            cell, rec = pick(Thing([nat]), "nameacct")
            code = nat.cell("idnatacct")
            name = _text(cell.value) if cell else None
            out[top] = Chain(name or (_text(code.value) if code else None),
                             _text(code.value) if code else None, "national_account",
                             cell if name else code, nat, {nat.audience_key},
                             {m for _, m in ends} | {nat.handles.get(
                                 (cell or code).handle, "[]") if (cell or code) else "[]"},
                             {nat.object_id})
            continue
        parents = {things[b].rep.object_id: m for i in ids for b, m in bill_to.get(i, ())
                   if b in things and things[b].rep.object_id != top}
        if len(parents) == 1:
            (parent, link_marks), = parents.items()
            heads.add(parent)
            pthing = tops[parent]
            cell, rec = pick(pthing, "name")
            code, _ = pick(pthing, "erp_code")
            out[top] = Chain(_text(cell.value) if cell else None,
                             _text(code.value) if code else None, "bill_to", cell, rec,
                             {r.audience_key for r in pthing.members},
                             {link_marks} | ({rec.handles.get(cell.handle, "[]")}
                                             if cell and rec else set()),
                             {r.object_id for r in pthing.members})
    for head in heads - set(out):   # a bill-to customer heads its own chain
        thing = tops[head]
        cell, rec = pick(thing, "name")
        code, _ = pick(thing, "erp_code")
        out[head] = Chain(_text(cell.value) if cell else None,
                          _text(code.value) if code else None, "bill_to", cell, rec,
                          set(), set())
    # else a store account named "<chain> - <store>" shared by CHAIN_MIN customers
    by_prefix: dict[str, list[tuple[str, str, Cell, Rec]]] = defaultdict(list)
    for top, thing in tops.items():
        if top in out:
            continue
        cell, rec = pick(thing, "name")
        got = chain_prefix(_text(cell.value) if cell else None)
        if got is not None:
            by_prefix[got[0]].append((top, got[1], cell, rec))
    for key, held in by_prefix.items():
        if len(held) < CHAIN_MIN:
            continue
        counts: dict[str, int] = defaultdict(int)
        for _top, text, _c, _r in held:
            counts[text] += 1
        name = sorted(counts, key=lambda t: (-counts[t], t))[0]
        # the name is the most common spelling of every store's: each store is read
        every = {r.object_id for t, *_ in held for r in tops[t].members}
        marks = {r.handles.get(c.handle, "[]") for _t, _x, c, r in held}
        for top, _text_, cell, rec in held:
            out[top] = Chain(name, None, "name_prefix", cell, rec, set(), set(marks), every)
    return out


CHAIN_MIN = 3
_SPLIT = re.compile(r"\s+-|-\s+|\s#|\(")


def chain_prefix(name: str | None) -> tuple[str, str] | None:
    """(key, text) of the chain a store account's name states ("TAKE 5 -Waverly",
    "Take 5 - Colorado Springs": "TAKE 5"), or None when the name has no store part or
    the part before it is too short to name a chain."""
    if not name:
        return None
    parts = _SPLIT.split(name, maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return None
    text = " ".join(parts[0].split()).strip(" .,-")
    key = re.sub(r"[^0-9a-z]+", " ", text.casefold()).strip()
    if len(key) < 3 or not re.search(r"[a-z]", key):
        return None
    return key, text


def add_chain(row: Row, customer: Thing | None, chains: Mapping[str, Chain],
              column: str = "customer_chain") -> None:
    """``column``: the chain of the row's customer (its national account or bill-to);
    what it was read from joins the row's audience and markings."""
    chain = chains.get(customer.rep.object_id) if customer is not None else None
    if chain is None or chain.name is None:
        row.values[column] = None
        return
    row.values[column] = chain.name
    row.audience |= chain.audience
    row.marks |= chain.marks
    for oid in chain.ids:
        row.read_record(oid, "")
    if chain.cell is not None:
        row.cites[column] = [chain.cell.handle, chain.cell.field_path]
        if chain.cell.marks not in ("", "[]"):
            row.col_marks[column] = chain.cell.marks




def money_of(row: Row, thing: Thing, column: str, prop: str,
             currency_prop: str = "currency") -> None:
    """Money column ``column`` from the first copy stating ``prop``, in that copy's own
    currency (the cell's, else that record's ``currency_prop``): never another copy's."""
    row.contest(column, thing, prop)
    cell, rec = pick(thing, prop)
    cur = (rec.cell(currency_prop), rec) if rec is not None else None
    money(row, column, cell, rec, cur)


INVOICE_PROPS = ("invoice_number", "bc_number", "order_number", "customer_number",
                 "customer_po", "status", "invoice_date", "due_date", "subtotal", "total_tax",
                 "total_amount", "remaining_amount", "currency", "exchange_rate",
                 "home_currency", "invoice_discount")


DOCUMENT_KIND_COL = ("document_kind", "text", "invoice or credit_note (a Sage credit note is a "
                     "negative invoice): count invoices over invoice only, sums net the credits")


@view("sales_invoices", "Every customer invoice once, Sage first; Business Central invoices "
      "carry pilot = true; every row carries its record_class (a test invoice is left out "
      "of this view at build, so none reads test here). A Sage credit note is a negative "
      "invoice (its amounts negative, its number CN...), so a sum of subtotal is net of credits; "
      "document_kind says which, and a COUNT of invoices or customers invoiced is over invoice only. An invoice keyed straight into Sage AR (no order-entry record) is a row from its receivable document, with no lines. "
      "Each amount in the invoice's own currency; total includes tax, subtotal is before tax.",
      [("invoice_number", "text", "invoice number"),
       DOCUMENT_KIND_COL,
       ("customer", "text", "customer name (the billed customer)"),
       ("customer_code", "text", "customer code on the invoice (customer_number), else the "
        "billed customer's own code (every copy's joined with ' / ' where its copies differ)"),
       ("invoice_date", "date", "invoice date"),
       ("due_date", "date", "due date"),
       ("order_number", "text", "the sales order it bills"),
       ("customer_po", "text", "customer PO"),
       ("status", "text", "BC status (Open, Paid, Canceled); Sage invoices state none"),
       ("subtotal", "money", "amount before tax (subtotal)"),
       ("tax", "money", "tax amount (total_tax)"),
       ("total", "money", "total including tax (total_amount)"),
       ("remaining", "money", "still to pay: BC states it; Sage: its receivable (open: due, settled: 0), else empty"),
        ("exchange_rate", "numeric", "Sage: home currency (CAD) per one unit of the invoice's "
         "currency, as the invoice states it (1 for a CAD invoice); BC states none"),
        CHAIN_COL,
        ("order_handle", "text", "the sales_orders row this invoice bills (join sales_orders on "
         "handle), resolved via SalesInvoice.bills / SalesInvoice.posted_for_order"),
        ("shipment_handle", "text", "the shipments row this invoice bills (join shipments on "
         "handle), resolved via SalesInvoice.for_shipment, SalesInvoiceLine.of_shipment, or the "
         "billed order's Shipment.ships link when unambiguous"),
        handle_col("customer", "the invoice's SalesInvoice.billed_to link")],
      reads=("SalesInvoice", "Customer", "SalesOrder", "Shipment", "SalesInvoiceLine", AR_OPEN),
      memos=("customers", "chains", "invoices", "ar_open", "credit_notes", "ar_invoices"),
      version=10, classed=True, grain=("invoice_number", "document_kind"))
def _sales_invoices(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating.pg.business_views_credits import ar_invoices, credit_notes
    seen: set[int] = set()
    for row in invoice_heads(rd).values():
        if id(row) not in seen:
            seen.add(id(row))
            row.values["document_kind"] = "invoice"
            yield row
    held = _invoice_numbers(rd)
    yield from [head for head, _line in credit_notes(rd, held) + ar_invoices(rd)]


def _invoice_numbers(rd: Reader) -> set[str]:
    """The invoice numbers the order-entry records hold (a credit note of one is no new row)."""
    return {n for row in invoice_heads(rd).values()
            if (n := row.values.get("invoice_number")) is not None}


def invoice_heads(rd: Reader) -> dict[str, Row]:
    """Invoice record id -> its invoice's row (one Row per real invoice, every copy's
    record id mapped to it; memoised: the invoice lines carry their invoice's columns)."""
    return rd.memo("invoices", lambda: _invoice_heads(rd))


def _resolve_invoice_order(
    thing: Thing,
    bills: Mapping[str, Sequence[tuple[str, str]]],
    posted_for: Mapping[str, Sequence[tuple[str, str]]],
    so_by_id: Mapping[str, Thing],
) -> tuple[Thing | None, set[str]]:
    """Resolve the one canonical SalesOrder cluster an invoice bills (via solid
    ``SalesInvoice.bills`` / ``SalesInvoice.posted_for_order`` links); on conflict, prefer
    the system-of-record (Sage) copies' links."""
    def _gather(members: Sequence[Rec]) -> tuple[dict[str, Thing], set[str]]:
        found: dict[str, Thing] = {}
        marks: set[str] = set()
        for m in members:
            for target_oid, lm in (*bills.get(m.object_id, ()), *posted_for.get(m.object_id, ())):
                ot = so_by_id.get(target_oid)
                if ot is not None:
                    found[ot.rep.object_id] = ot
                    marks.add(lm)
        return found, marks

    found, marks = _gather(thing.members)
    if len(found) > 1:
        mine = [m for m in thing.members if system_of(m.binding) == ORDER_RECORD_SYSTEM]
        if mine:
            found, marks = _gather(mine)
    if len(found) != 1:
        return None, set()
    return next(iter(found.values())), marks


def _invoice_heads(rd: Reader, *, include_test: bool = False) -> dict[str, Row]:
    recs = rd.records("SalesInvoice", INVOICE_PROPS)
    customers, things = customer_things(rd)
    billed = rd.linked("SalesInvoice.billed_to", recs, customers)
    chains = customer_chains(rd)

    # Lightweight shell reads for SalesOrder and Shipment clusters so every invoice carries
    # canonical order_handle (SalesInvoice.bills / posted_for_order -> biz.sales_orders.handle)
    # and shipment_handle (SalesInvoice.for_shipment / SalesInvoiceLine.of_shipment /
    # Shipment.ships -> biz.shipments.handle) with column-scoped Door v2 ACL provenance.
    so_recs = rd.records("SalesOrder", ())
    so_by_id: dict[str, Thing] = (
        {r.object_id: t for t in rd.clusters("SalesOrder", so_recs) for r in t.members}
        if so_recs else {}
    )
    bills = rd.linked("SalesInvoice.bills", recs, so_recs) if so_recs else {}
    posted_for = rd.linked("SalesInvoice.posted_for_order", recs, so_recs) if so_recs else {}

    ship_recs = rd.records("Shipment", ())
    ship_by_id: dict[str, Thing] = (
        {r.object_id: t for t in rd.clusters("Shipment", ship_recs) for r in t.members}
        if ship_recs else {}
    )
    direct_ship = rd.linked("SalesInvoice.for_shipment", recs, ship_recs) if ship_recs else {}
    ships_by_order: dict[str, list[tuple[str, str]]] = defaultdict(list)
    if ship_recs and so_recs:
        for sh_oid, ends in rd.linked("Shipment.ships", ship_recs, so_recs).items():
            for so_oid, lm in ends:
                ot = so_by_id.get(so_oid)
                if ot is not None:
                    ships_by_order[ot.rep.object_id].append((sh_oid, lm))
    inv_line_ships: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    if ship_recs:
        inv_line_ids = rd.ids("SalesInvoiceLine")
        if inv_line_ids:
            line_to_ship = rd.linked("SalesInvoiceLine.of_shipment", inv_line_ids, ship_recs)
            if line_to_ship:
                line_to_inv = rd.linked(INVOICE_LINE_LINK, line_to_ship, recs)
                for ln_oid, inv_ends in line_to_inv.items():
                    sh_ends = line_to_ship.get(ln_oid, ())
                    for inv_oid, lo_lm in inv_ends:
                        for sh_oid, sh_lm in sh_ends:
                            inv_line_ships[inv_oid].append((sh_oid, sh_lm, ln_oid, lo_lm))

    out: dict[str, Row] = {}
    for thing in rd.clusters("SalesInvoice", recs):
        row = Row(thing)
        if fill(row, thing, "invoice_number", "invoice_number") is None:
            fill(row, thing, "invoice_number", "bc_number")
        customer = customer_link(row, thing, billed, things, ORDER_RECORD_SYSTEM)
        add_chain(row, customer, chains)
        fill(row, thing, "customer_code", "customer_number")
        code_from_party(row, "customer_code", customer, PARTY_MERGE["Customer"].code_props)
        fill(row, thing, "invoice_date", "invoice_date", to_date)
        fill(row, thing, "due_date", "due_date", to_date)
        fill(row, thing, "order_number", "order_number")
        fill(row, thing, "customer_po", "customer_po")
        # the one record class; a test invoice is not one of this view's rows (as before
        # record_class: thirty-odd invoice reads filter pilot alone and count every row
        # else, so it stays out at build; its own record page still reads it)
        if classify(row, rd, pilot=bc_only(thing.members),
                    labels=("invoice_number", "order_number", "customer_po"),
                    parties=("customer",)) == "test" and not include_test:
            continue
        fill(row, thing, "status", "status")
        for column, prop in (("subtotal", "subtotal"), ("tax", "total_tax"),
                             ("total", "total_amount"), ("remaining", "remaining_amount")):
            money_of(row, thing, column, prop)
        from operating.pg.business_views_credits import remaining_from_receivable; remaining_from_receivable(row, rd)
        order_thing, order_lmarks = _resolve_invoice_order(thing, bills, posted_for, so_by_id)
        if order_thing is not None:
            row.values["order_handle"] = _rep_handle(order_thing.rep)
            for rec in order_thing.members:
                row.read_record(rec.object_id, "*", column="order_handle")
            for lm in order_lmarks | order_thing.link_marks:
                row.col_link_marks["order_handle"].add(lm)
        else:
            row.values["order_handle"] = None

        # Resolve canonical shipment_handle: direct solid link, else invoice lines'
        # SalesInvoiceLine.of_shipment, else billed order's Shipment.ships (unambiguous 1).
        ship_thing: Thing | None = None
        ship_extra_oids: set[str] = set()
        ship_lmarks: set[str] = set()
        d_found: dict[str, Thing] = {}
        d_marks: set[str] = set()
        for m in thing.members:
            for sh_oid, lm in direct_ship.get(m.object_id, ()):
                st = ship_by_id.get(sh_oid)
                if st is not None:
                    d_found[st.rep.object_id] = st
                    d_marks.add(lm)
        if len(d_found) == 1:
            ship_thing = next(iter(d_found.values()))
            ship_lmarks = d_marks | ship_thing.link_marks
        elif not d_found:
            l_found: dict[str, Thing] = {}
            l_marks: set[str] = set()
            l_oids: set[str] = set()
            for m in thing.members:
                for sh_oid, sh_lm, ln_oid, lo_lm in inv_line_ships.get(m.object_id, ()):
                    st = ship_by_id.get(sh_oid)
                    if st is not None:
                        l_found[st.rep.object_id] = st
                        l_marks.add(sh_lm)
                        l_marks.add(lo_lm)
                        l_oids.add(ln_oid)
            if len(l_found) == 1:
                ship_thing = next(iter(l_found.values()))
                ship_extra_oids = l_oids
                ship_lmarks = l_marks | ship_thing.link_marks
            elif not l_found and order_thing is not None:
                o_found: dict[str, Thing] = {}
                o_marks: set[str] = set()
                for sh_oid, lm in ships_by_order.get(order_thing.rep.object_id, ()):
                    st = ship_by_id.get(sh_oid)
                    if st is not None:
                        o_found[st.rep.object_id] = st
                        o_marks.add(lm)
                if len(o_found) == 1:
                    ship_thing = next(iter(o_found.values()))
                    ship_extra_oids = {rec.object_id for rec in order_thing.members}
                    ship_lmarks = (
                        o_marks | ship_thing.link_marks | order_lmarks | order_thing.link_marks
                    )
        if ship_thing is not None:
            row.values["shipment_handle"] = _rep_handle(ship_thing.rep)
            for rec in ship_thing.members:
                row.read_record(rec.object_id, "*", column="shipment_handle")
            for oid in ship_extra_oids:
                row.read_record(oid, "*", column="shipment_handle")
            for lm in ship_lmarks:
                row.col_link_marks["shipment_handle"].add(lm)
        else:
            row.values["shipment_handle"] = None

        row.fx = invoice_rate(row, thing)
        row.discount = header_money(thing, "invoice_discount")
        row.subtotal_stated = header_money(thing, "subtotal")
        row.currency_stated = header_currency(thing, ("currency", "subtotal", "total_amount"))
        row.home_currency_stated = header_currency(thing, ("home_currency",))
        for r in thing.members:
            out[r.object_id] = row
    return out


def header_currency(thing: Thing, props: Sequence[str] = ("currency",)
                    ) -> tuple[str, tuple[Cell, Rec]] | None:
    """An invoice header's stated currency (from ``currency`` value or a money cell's
    currency) with the cell and record it came from; None when no copy states one."""
    for prop in props:
        for rec in thing.members:
            cell = rec.cell(prop)
            if cell is None:
                continue
            code = to_currency(cell.value) if prop in ("currency", "home_currency") else to_currency(cell.currency)
            if code is not None:
                return code, (cell, rec)
    return None


def header_money(thing: Thing, prop: str) -> tuple[Decimal, str, tuple[Cell, Rec]] | None:
    """An invoice header's own money cell ``prop`` (Sage ``invnetnotx`` subtotal,
    ``invdiscamt`` discount) from the first copy stating it with a currency; None when
    none states one."""
    for rec in thing.members:
        cell = rec.cell(prop)
        amount = _amount(cell)
        if amount is not None and cell is not None and to_currency(cell.currency):
            return amount, to_currency(cell.currency), (cell, rec)
    return None


def over_subtotal(head: Any, revenues: Sequence[Any]) -> bool:
    """Whether an invoice's lines (their ``line_economics`` revenue) must be reconciled to
    its header (``reconcile_to_subtotal``): they sum to more than the header's subtotal in
    its currency, or they cannot be summed in it (a line unpriced or in another currency)
    while the header states a discount."""
    sub = getattr(head, "subtotal_stated", None)
    if sub is None or not revenues:
        return False
    if any(r is None or r[1] != sub[1] for r in revenues):
        disc = getattr(head, "discount", None)
        return disc is not None and disc[0] != 0
    return sum((cents(r[0]) for r in revenues), Decimal(0)) > cents(sub[0])


def reconcile_to_subtotal(head: Any, lines: Sequence[dict[str, Any]]) -> None:
    """An invoice's line revenue made to add up to its header's subtotal, the figure its
    source states before tax.

    Sage's header subtotal (``invnetnotx``) is the lines' extended amounts less every
    discount the invoice takes, and its tax is reckoned on it. A line states only its own
    discount (``invdisc``): on 94 of 81,735 Sage invoices (11-21) the header took more
    (``invdiscamt``) than its lines carry, so the lines summed above the subtotal (by
    30.68 on IN1000180001, 95.47 on 1000105025, whose lines carry 100.51 of their own and
    the header 95.47 more). What the lines hold above the subtotal is taken off them in
    proportion to their revenue, to the cent (largest remainder), so they sum to it
    exactly; lines at or below the subtotal stay as stated (nothing is added to a line).
    Lines that cannot be summed in the subtotal's currency (one unpriced or in another
    currency) under a header that states a discount are left without revenue
    (``revenue_unknown``): the gross is never stated as the net. The header's subtotal
    (and discount) cells join each changed line's revenue and margin citations and
    markings."""
    sub = getattr(head, "subtotal_stated", None)
    if sub is None or not lines:
        return
    amount, currency, sub_cell = sub
    revs = [x["got"]["revenue"] for x in lines]
    if any(r is None or r[1] != currency for r in revs):
        disc = getattr(head, "discount", None)
        if disc is not None and disc[0] != 0:
            for line in lines:
                _unstate_revenue(line["got"])
        return
    base = sum((cents(r[0]) for r in revs), Decimal(0))
    excess = base - cents(amount)
    if excess <= 0 or base <= 0:
        return
    cited = [sub_cell]
    disc = getattr(head, "discount", None)
    if disc is not None and disc[0] != 0:
        cited.append(disc[2])
    raw = [excess * cents(r[0]) / base for r in revs]
    parts = [q.quantize(Decimal("0.01"), rounding="ROUND_FLOOR") for q in raw]
    left = int((excess - sum(parts, Decimal(0))) / Decimal("0.01"))
    for i in sorted(range(len(raw)), key=lambda k: (parts[k] - raw[k], k))[:left]:
        parts[i] += Decimal("0.01")
    for line, part in zip(lines, parts):
        economics = line["got"]
        rev = economics["revenue"]
        economics["revenue"] = (cents(rev[0]) - part, rev[1], rev[2] + cited)
        margin = economics["margin"]
        if margin is not None:
            economics["margin"] = (margin[0] - part, margin[1], margin[2] + cited)


def _unstate_revenue(economics: dict[str, Any]) -> None:
    economics["revenue"] = economics["margin"] = None
    economics["basis"] = "revenue_unknown"


@dataclass(frozen=True)
class Rate:
    """An invoice's stated exchange rate: ``home`` currency per one unit of ``source``."""
    rate: Decimal
    source: str
    home: str
    cells: tuple[tuple[Cell, Rec], ...]


def invoice_rate(row: Row, thing: Thing) -> Rate | None:
    """The invoice header's own exchange rate (Sage inrate with insourcurr/inhomecurr: home
    = source x rate), read from ONE copy that states all three; anything missing,
    unreadable or not positive gives None (no conversion, the margin stays unstated)."""
    for rec in thing.members:
        rate, src, home = (rec.cell(p) for p in ("exchange_rate", "currency", "home_currency"))
        if rate is None or src is None or home is None:
            continue
        value, s_code, h_code = _amount(rate), to_currency(src.value), to_currency(home.value)
        if value is None or value <= 0 or s_code is None or h_code is None:
            break
        row.read(rate, "exchange_rate", value, rec=rec)
        return Rate(value, s_code, h_code, ((rate, rec), (src, rec), (home, rec)))
    row.read(None, "exchange_rate")
    return None


INVOICE_LINE_PROPS = ("invoiced_quantity", "unit_price", "amount_excluding_tax",
                      "extended_amount", "invoice_discount_share", "unit_cost",
                      "unit_conversion", "cost_unit_conversion", "sage_item_code",
                      "description", "line_type")
# Sage OE invoice detail line types (oe_invoice_detail.linetype): 1 an item, 2 a
# miscellaneous charge; BC states its own word (Item, ...)
SAGE_LINE_TYPES = {"1": "item", "2": "misc"}
INVOICE_LINE_LINK = "SalesInvoiceLine.line_of"
INVOICE_ITEM_LINK = "SalesInvoiceLine.for_item"


def _amount(cell: Cell | None) -> Decimal | None:
    if cell is None:
        return None
    return to_decimal(cell.num if cell.num is not None else cell.value)


def _money_cell(row: Row, column: str, amount: Decimal | None, currency: str | None,
                cells: Sequence[tuple[Cell, Rec]]) -> None:
    """A derived money column (``amount`` in ``currency``), cited to the first of the
    cells it was computed from; every cell's marking joins the column's (the strictest
    reader rule: a reader lacking any of them is withheld the column)."""
    if amount is None or currency is None or not cells:
        row.values[column] = row.values[column + "_currency"] = None
        return
    row.values[column], row.values[column + "_currency"] = cents(amount), currency
    first = cells[0][0]
    row.cites[column] = row.cites[column + "_currency"] = [first.handle, first.field_path]
    for c, _r in cells:
        row.mark(column, c.marks)
        row.mark(column + "_currency", c.marks)
    for c, r in cells:
        row.used(r, c)


def line_economics(rec: Rec, fx: Rate | None = None,
                   header_currency: tuple[str, tuple[Cell, Rec]] | None = None,
                   home_currency: tuple[str, tuple[Cell, Rec]] | None = None) -> dict[str, Any]:
    """One invoice line's revenue, cost and margin as its source states them, never mixing
    currencies: revenue = the amount before tax (BC amount_excluding_tax; Sage the
    extended amount less its share of the invoice discount); cost = quantity x unit cost
    converted from the selling unit to the costing unit (Sage: quantity x unit_conversion
    / cost_unit_conversion x unit cost; a stated unit cost of 0 or none is an unknown cost,
    never a free line); margin = revenue - cost in the revenue's currency. When a line's own amount cell carries no
    currency code (e.g. a Sage detail capture whose currency sits on the invoice header),
    revenue falls back to ``header_currency`` and cost falls back to ``home_currency``
    (or ``fx.home``), carrying the header currency cell's citation and marks. Sage states
    cost in the home currency: a line sold in another currency has its cost converted at
    its OWN invoice's stated rate (``fx``: cost / rate, only when the revenue is in the
    invoice's currency and the cost in its home currency; basis
    cost_converted_at_invoice_rate), else the margin is unstated."""
    out: dict[str, Any] = {"revenue": None, "cost": None, "margin": None,
                           "basis": "cost_unknown", "cells": {}}
    qty = rec.cell("invoiced_quantity")
    excl = rec.cell("amount_excluding_tax")
    ext = rec.cell("extended_amount")
    disc = rec.cell("invoice_discount_share")
    excl_cur = to_currency(excl.currency) if excl is not None else None
    ext_cur = to_currency(ext.currency) if ext is not None else None
    if _amount(excl) is not None and (excl_cur or header_currency is not None):
        cur = excl_cur or header_currency[0]
        used = [(excl, rec)] + ([] if excl_cur else [header_currency[1]])
        out["revenue"] = (_amount(excl), cur, used)
    elif _amount(ext) is not None and (ext_cur or header_currency is not None):
        cur = ext_cur or header_currency[0]
        used = [(ext, rec)] + ([] if ext_cur else [header_currency[1]])
        amount = _amount(ext)
        if _amount(disc) is not None and _amount(disc) != 0:
            disc_cur = to_currency(disc.currency) or (header_currency[0] if header_currency is not None else None)
            if disc_cur != cur:
                amount = None   # a discount in another currency: revenue unknown
            else:
                amount -= _amount(disc)
                used.append((disc, rec))
                if to_currency(disc.currency) is None and header_currency is not None and header_currency[1] not in used:
                    used.append(header_currency[1])
        if amount is not None:
            out["revenue"] = (amount, cur, used)
    ucost = rec.cell("unit_cost")
    cost_amount, q = _amount(ucost), _amount(qty)
    cost_cur = to_currency(ucost.currency) if ucost is not None else None
    cost_extra: list[tuple[Cell, Rec]] = []
    if cost_amount is not None and cost_cur is None:
        if home_currency is not None:
            cost_cur = home_currency[0]
            cost_extra = [home_currency[1]]
        elif fx is not None:
            cost_cur = fx.home
            cost_extra = list(fx.cells)
    # a stated unit cost of 0 (or below) is no cost: cost and margin stay unknown
    # (``cost_unknown``), never 100% margin; the measures say how much revenue it holds
    if cost_amount is not None and cost_amount > 0 and cost_cur is not None:
        if q is not None:
            conv, cconv = rec.cell("unit_conversion"), rec.cell("cost_unit_conversion")
            c1, c2 = _amount(conv), _amount(cconv)
            if conv is None and cconv is None:
                out["cost"] = (q * cost_amount, cost_cur, [(ucost, rec), (qty, rec), *cost_extra])
            elif c1 is not None and c2 is not None and c1 > 0 and c2 > 0:
                out["cost"] = (q * c1 / c2 * cost_amount, cost_cur,
                               [(ucost, rec), (qty, rec), (conv, rec), (cconv, rec), *cost_extra])
    rev, cost = out["revenue"], out["cost"]
    if rev is not None and cost is not None:
        if rev[1] == cost[1]:
            out["margin"] = (cents(rev[0]) - cents(cost[0]), rev[1], rev[2] + cost[2])
            out["basis"] = "same_currency"
        elif fx is not None and fx.source == rev[1] and fx.home == cost[1]:
            out["margin"] = (cents(rev[0]) - cents(cost[0] / fx.rate), rev[1],
                             rev[2] + cost[2] + list(fx.cells))
            out["basis"] = "cost_converted_at_invoice_rate"
        else:
            out["basis"] = "cost_in_other_currency"
    elif rev is None:
        out["basis"] = "revenue_unknown"
    return out


@view("sales_invoice_lines", "Every line of every customer invoice (sales_invoices: Sage "
      "first; Business Central lines carry pilot = true): product, quantity and its unit, revenue "
      "(before tax, after the invoice discount), cost and margin per line, each in its own "
      "currency. Sage states unit cost in the home currency (CAD): a line sold in another "
      "currency has its cost converted at its own invoice's exchange rate for the margin "
      "(margin_basis = cost_converted_at_invoice_rate; cost stays as stated, in CAD). A Sage "
      "credit note is one negative line (line_type = credit_note, margin_basis = credit_note: "
      "no cost is stated, so no margin); an invoice keyed straight into AR is one line too (ar_invoice, no_items: its subtotal, no item or cost); document_kind says invoice or credit_note.",
      [("invoice_number", "text", "the invoice's number"),
       DOCUMENT_KIND_COL,
       ("invoice_date", "date", "the invoice's date"),
       ("customer", "text", "the billed customer"), CHAIN_COL,
       ("item_code", "text", "the product's item code"),
       ("item_name", "text", "the product's name"),
       ("category", "text", "the product's category: " + CATEGORY_DOC),
       ("description", "text", "line description"),
       ("line_type", "text", "item or misc (a miscellaneous charge); credit_note (a Sage "
        "credit note's negative amount before tax); ar_invoice (an invoice keyed into AR, its subtotal); BC states its own"),
       ("quantity", "numeric", "quantity invoiced"),
       ("quantity_unit", "text", "unit of quantity (sums only within one unit)"),
       ("unit_price", "money", "price per unit"),
       ("revenue", "money", "line revenue before tax, after its share of the invoice discount"),
       ("unit_cost", "money", "cost per costing unit as the source states it; NULL when "
        "the source holds no cost for the line (Sage's 0: margin_basis cost_unknown)"),
       ("cost", "money", "line cost: quantity x unit cost (Sage: converted from the selling "
        "unit to the costing unit)"),
       ("margin", "money", "revenue - cost in the revenue's currency (a CAD cost converted "
        "at the invoice's own exchange rate when sold in another currency)"),
       ("margin_pct", "numeric", "margin / revenue x 100 (2 decimals)"),
       ("margin_basis", "text", "same_currency or cost_converted_at_invoice_rate (margin "
        "stated); cost_in_other_currency (no usable invoice rate), cost_unknown (no cost "
        "stated: a unit cost of 0 or none), credit_note (a credit note states no cost), no_items (Sage holds "
        "no item or cost for an invoice keyed into AR) or revenue_unknown (margin unstated)"),
       ("invoice_handle", "text", "the sales_invoices row it is a line of (join "
        "sales_invoices on handle), through its SalesInvoiceLine.line_of link"),
       ("customer_code", "text", "the invoice's customer_code (sales_invoices)"),
       handle_col("customer", "its invoice's SalesInvoice.billed_to link (the invoice's "
                  "customer_handle)"),
       handle_col("product", "its line's item link: the key to join products on (item_code "
                  "is the code the line states, which the product row may carry differently)")],
      reads=("SalesInvoiceLine", "SalesInvoice", "Customer", "Product", AR_OPEN),
      memos=("customers", "chains", "invoices", "products", "ar_open", "credit_notes", "ar_invoices"),
      version=12, classed=True, grain=RECORD_GRAIN)
def _sales_invoice_lines(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    heads = invoice_heads(rd)
    recs = rd.records("SalesInvoiceLine", INVOICE_LINE_PROPS)
    of = rd.linked(INVOICE_LINE_LINK, recs, heads)
    products, pthings = product_things(rd)
    item_of = rd.linked(INVOICE_ITEM_LINK, recs, products)
    things = rd.clusters("SalesInvoiceLine", recs)

    def head_of(thing: Thing) -> tuple[Any, list]:
        ends = [e for r in thing.members for e in of.get(r.object_id, ())]
        invoices = {id(heads[i]): heads[i] for i, _m in ends}
        # its invoice not held (removed), or two invoices: not this line's
        return (next(iter(invoices.values())) if len(invoices) == 1 else None), ends

    # first the invoices whose lines must be reconciled to their subtotal: their lines
    # are held until every line of the invoice is read, the rest go out as read
    revenues: dict[int, tuple[Any, list]] = {}
    for thing in things:
        head, _ends = head_of(thing)
        if head is not None:
            revenues.setdefault(id(head), (head, []))[1].append(
                line_economics(
                    thing.rep, getattr(head, "fx", None),
                    header_currency=getattr(head, "currency_stated", None),
                    home_currency=getattr(head, "home_currency_stated", None),
                )["revenue"])
    over = {key for key, (head, revs) in revenues.items() if over_subtotal(head, revs)}
    del revenues
    held: dict[int, tuple[Row, list[dict[str, Any]]]] = {}
    for thing in things:
        head, ends = head_of(thing)
        if head is None:
            continue
        row = Row(thing)
        # a line is of its invoice's class (``CLASS_INHERIT``)
        row.inherit(head, (*((c, c) for c in ("invoice_number", "invoice_date", "customer",
                                              "customer_chain", "customer_handle",
                                              "customer_code")), *CLASS_INHERIT))
        row.marks |= {m for _i, m in ends}
        row.values["invoice_handle"] = head.handle
        product = name_linked(row, [e for r in thing.members for e in item_of.get(r.object_id, ())],
                              pthings, "item_name")
        party_handle(row, "product", product)
        if fill(row, thing, "item_code", "sage_item_code") is None and product is not None:
            if fill(row, product, "item_code", "code") is None:
                fill(row, product, "item_code", "erp_code")
        if product is not None:
            fill_category(row, product)
        else:
            row.values["category"] = None
        fill(row, thing, "description", "description")
        kind = fill(row, thing, "line_type", "line_type")
        if kind is not None:
            row.values["line_type"] = SAGE_LINE_TYPES.get(kind, kind.lower())
        rec = thing.rep
        qty = rec.cell("invoiced_quantity")
        q = _amount(qty)
        row.read(qty if q is not None else None, "quantity", q, rec=rec)
        unit = _text(qty.unit) if q is not None else None
        row.read(qty if unit else None, "quantity_unit", unit.upper() if unit else None, rec=rec)
        hcur = getattr(head, "currency_stated", None)
        hhome = getattr(head, "home_currency_stated", None)
        for column, prop, cur_fb in (
            ("unit_price", "unit_price", hcur[1] if hcur is not None else None),
            ("unit_cost", "unit_cost", hhome[1] if hhome is not None else None),
        ):
            cell = rec.cell(prop)
            money(row, column, cell, rec if cell is not None else None, currency=cur_fb)
        got = line_economics(rec, getattr(head, "fx", None),
                             header_currency=hcur, home_currency=hhome)
        if id(head) in over:
            held.setdefault(id(head), (head, []))[1].append({"row": row, "rec": rec,
                                                             "got": got})
            continue
        yield _line_money(row, got)
    for head, lines in held.values():
        reconcile_to_subtotal(head, lines)
        for line in lines:
            yield _line_money(line["row"], line["got"])
    from operating.pg.business_views_credits import ar_invoices, credit_notes
    for _head, line in credit_notes(rd, _invoice_numbers(rd)) + ar_invoices(rd):
        yield line


def _line_money(row: Row, got: dict[str, Any]) -> Row:
    """A line's revenue, cost and margin columns from its economics (``line_economics``;
    reconciled to its invoice's subtotal: ``reconcile_to_subtotal``)."""
    for column in ("revenue", "cost", "margin"):
        part = got[column]
        if part is None:
            _money_cell(row, column, None, None, ())
        else:
            _money_cell(row, column, part[0], part[1], part[2])
    rev, margin = got["revenue"], got["margin"]
    row.values["margin_pct"] = (cents(margin[0] / cents(rev[0]) * 100)
                                if margin is not None and cents(rev[0]) != 0 else None)
    row.values["margin_basis"] = got["basis"]
    row.values["document_kind"] = "invoice"
    # what the margin was read from guards its share and basis too (a finance-marked
    # unit cost never shows through margin_pct)
    guard = row.col_marks.get("margin") or row.col_marks.get("cost")
    for column in ("margin_pct", "margin_basis"):
        if guard:
            row.col_marks[column] = guard
        if "margin" in row.cites:
            row.cites[column] = row.cites["margin"]
    return row


# --------------------------------------------------------------------------- sales orders

SO_EXTRA = ("order_number", "customer_po", "fm_erp_code", "erp_code", "order_date",
            "salesperson_code", "sage_salesperson_code", "sage_order_type")
# Sage OE order types (oe_order_header.type, read from the data: 73.8k type 1, 1.5k type 4
# whose complete code is 3, the quotes' "completed"); anything else is "other"
SAGE_ORDER_TYPES = {"1": "order", "4": "quote"}
SO_LINE_PROPS = ("shipped_quantity", "uom", "sage_item_code", "description", "line_type",
                 "outstanding_quantity", "shipment_date")
ORDER_LINK = "SalesOrder.ordered_by"
# the system of record for customer orders: an order no copy of which it holds (FileMaker
# order entry, a Portal-only order, a BC pilot order) is left out of plx.business reads by
# default (on the served data a third of those are unlinked copies of Sage orders: same
# customer and PO)
ORDER_RECORD_SYSTEM = "sage"
OF_RECORD_DOC = ("true: a Sage order header carries the order; false: held only in "
                 "FileMaker order entry, the Portal or BC")
COPY_OF_RECORD = "copy_of_record"
ORDER_ENTRY_FORM = "order_entry_form"
COPY_OF_RECORD_DOC = ("true: an order held only outside Sage that is the SAME order as one order "
                      "of record (same customer and customer PO, that pair held by exactly one "
                      "order of record and one other order; whatever its status): the order of "
                      "record is the one counted, so a count or sum over orders leaves this "
                      "row out; false otherwise")
ORDER_ENTRY_FORM_DOC = ("true: a FileMaker order-entry form held by no other system (the "
                        "customer's PO as it was taken in: no order number, date or value; "
                        "the order is its Sage order), left out of a count or sum over orders "
                        "like copy_of_record; false otherwise")
ITEM_LINK = "SalesOrderLine.for_item"
# The systems whose order copies state the order's currency (``order_value``: the one
# rule of an order's currency of record, every surface's)
from operating.order_value import CURRENCY_STATED_BY  # noqa: E402


@dataclass
class Order:
    """One real customer order as the one sales-order rule reads it."""
    thing: Thing
    status: str
    reason: str | None
    wanted: Any                      # sales_order_status.Requested
    value: Any                       # order_value.OrderValue (the copy that has one)
    lines: list[str]                 # the line-carrying copy's held lines
    carrier: Rec | None              # that copy
    reads: dict[str, set[str]]       # other records its status and value read (Row.reads)
    link_marks: set[str]             # markings of the links its status and value followed
    basis: str = "rule"              # sage: Sage's own complete code decided the status
    order_type: str | None = None    # Sage's order type (order, quote, other)
    currency: str | None = None      # the order's currency of record (``order_currency``)
    currency_basis: str | None = None   # invoice, sage_order, bc_order, customer or why none
    currency_from: tuple[str, str, str] | None = None   # (record id, handle, field path)
    outstanding: Decimal | None = None    # sum of the lines' stated quantity still to ship
    ordered_on: dt.date | None = None     # the earliest order date any copy states
    last_invoice: dt.date | None = None   # the newest date of an invoice billing it
    # every day the records show work on it (``_activity``): its order dates, the dates of
    # the invoices billing it and of the shipments shipping it (settled links)
    activity: tuple[dt.date, ...] = ()


def order_currency(group: Sequence[Rec], invoices: Sequence[Rec], customer: Thing | None
                   ) -> Any:
    """The order's currency of record (``order_value.currency_of_record``, the one rule
    ``plx.object`` and the engine's cards use too) from its copies, its settled billing
    invoices and its one customer (None: no one customer)."""
    from operating import order_value as ov

    def rows(recs: Iterable[Rec], props: Sequence[str]) -> list[dict[str, Any]]:
        return [r for rec in recs for got in rec.rows(props).values() for r in got]
    return ov.currency_of_record(rows(group, ov.COPY_CURRENCY_PROPS),
                                 rows(invoices, ov.INVOICE_CURRENCY_PROPS),
                                 rows(customer.members if customer else (),
                                      ov.CUSTOMER_CURRENCY_PROPS))


def _cite_of(row: Mapping[str, Any] | None) -> tuple[str, str, str] | None:
    if not row:
        return None
    return (str(row.get("object_id")), str(row.get("l1_handle")), str(row.get("field_path")))


def sales_orders_model(rd: Reader) -> dict[str, Any]:
    return rd.memo("sales_orders", lambda: _sales_orders_model(rd))


def _sales_orders_model(rd: Reader) -> dict[str, Any]:
    """Every customer order once (settled identity clusters), each judged by the one
    status rule (``sales_order_status``, as the proactive engine reads it: closed when any
    copy is; a lead shipment or invoice, a closed lead twin, an unknown copy or no line on
    any copy leaves it unknown, never open) and valued by ``order_value.judge``."""
    from operating import order_value as ov
    from operating import po_status
    from operating import sales_order_status as so

    header = (*so.READ_PROPS, so.DATE_PROP, *so.OWN_DAYS, ov.TOTAL, ov.CURRENCY, ov.SUBTOTAL,
              *SO_EXTRA)
    found = rd.records(so.TYPE, tuple(dict.fromkeys(header)))
    things = rd.clusters(so.TYPE, found)
    root = {r.object_id: t.rep.object_id for t in things for r in t.members}
    lines = rd.records(ov.LINE_TYPE, tuple(dict.fromkeys(
        (*ov.LINE_PROPS, *ov.LINE_TEXT, *ov.CHECK_PROPS, *SO_LINE_PROPS))))
    line_ids = rd.ids(ov.LINE_TYPE)
    invoices = rd.records(ov.INVOICE_TYPE, (*ov.INVOICE_PROPS, "invoice_date"))
    invoice_ids = rd.ids(ov.INVOICE_TYPE)
    held_from = {"Shipment": rd.ids("Shipment"), ov.INVOICE_TYPE: invoice_ids}
    settled = set(ov.SETTLED)
    # fulfilment: a settled shipment or invoice (True), else a lead one (False)
    fulfilled: dict[str, bool] = {}
    fulfil_read: dict[str, set[str]] = defaultdict(set)
    followed: dict[str, set[str]] = defaultdict(set)   # order record -> link markings
    shipped_by: dict[str, set[str]] = defaultdict(set)   # order record -> settled shipments
    for a, b, m, lt, tier in rd.link_rows(so.FULFILLED_LINKS, None):
        if b in found and a in held_from[lt.split(".", 1)[0]]:
            fulfilled[b] = fulfilled.get(b, False) or tier in settled
            fulfil_read[b].add(a)
            followed[b].add(m or "[]")
            if lt.startswith("Shipment.") and tier in settled:
                shipped_by[b].add(a)
    # the day each shipment went out: work on the order it ships (``_activity``)
    ship_days = ({oid: to_date(c.value) for oid, rec in rd.records("Shipment", ("ship_date",))
                  .items() if (c := rec.cell("ship_date")) is not None}
                 if shipped_by else {})
    lines_of: dict[str, set[str]] = defaultdict(set)
    for a, b, m, _lt, tier in rd.link_rows([so.LINE_OF], None):
        if b in found and a in line_ids and tier in settled:
            lines_of[b].add(a)
            followed[b].add(m or "[]")
    # a line two orders hold is neither's (never valued or listed twice)
    shared = {ln for ln, n in Counter(ln for got in lines_of.values() for ln in got).items()
              if n > 1}
    for got in lines_of.values():
        got -= shared
    lined = {b for b, got in lines_of.items() if got}
    billed: dict[str, set[str]] = defaultdict(set)
    for a, b, m, _lt, tier in rd.link_rows(list(ov.BILLS), ov.SETTLED):
        if a in invoice_ids and b in found:
            billed[a].add(b)
            followed[b].add(m or "[]")
    invoices_of: dict[str, set[str]] = defaultdict(set)
    for inv, orders in billed.items():
        for o in orders:
            invoices_of[o].add(inv)
    lead_twins: dict[str, set[str]] = defaultdict(set)
    solid_twin_edges: list[tuple[str, str, str]] = []
    solid_set = set(SOLID_TIERS)
    for a, b, m, _lt, tier in rd.link_rows(so.twin_links(), None):
        if a in found and b in found and root[a] != root[b]:
            lead_twins[root[a]].add(b)
            lead_twins[root[b]].add(a)
            followed[a].add(m or "[]")
            followed[b].add(m or "[]")
            if tier in solid_set:
                solid_twin_edges.append((root[a], root[b], m or "[]"))
    binding = {oid: po_status.binding_of(oid) or "" for oid in found}
    props = {oid: rec.rows(header) for oid, rec in found.items()}
    state = {oid: so.record_status(props[oid], binding=binding[oid],
                                   fulfilled=fulfilled.get(oid, False)) for oid in found}
    grouped: dict[str, list] = defaultdict(list)
    for oid in found:
        own = [r.get("value") for n in so.OWN_DAYS for r in props[oid].get(n, ())]
        for r in props[oid].get(so.DATE_PROP, ()):
            grouped[binding[oid]].append((so.day_of(r), own))
    defaults = so.date_defaults(grouped)

    # the order's currency of record (``order_currency``): its customer is the one its
    # copies link (the system of record's copies' links first), one real customer only
    customers, cthings = customer_things(rd)
    ordered_by = rd.linked(ORDER_LINK, found, customers)

    def customer_of(group: Sequence[Rec]) -> Thing | None:
        for recs in ([r for r in group if system_of(r.binding) == ORDER_RECORD_SYSTEM], group):
            reps = {cthings[c].rep.object_id: cthings[c] for r in recs
                    for c, _m in ordered_by.get(r.object_id, ()) if c in cthings}
            if reps:
                return next(iter(reps.values())) if len(reps) == 1 else None
        return None

    def value_of(oid: str, of_record: Any) -> Any:
        own = props[oid]
        closed = so.record_status(own, binding=binding[oid]).cls == so.CLOSED
        got_lines = [lines[ln].rows(ov.LINE_PROPS + ov.LINE_TEXT + ov.CHECK_PROPS)
                     if ln in lines else {} for ln in sorted(lines_of.get(oid, ()))]
        got_inv = [(invoices[i].rows(ov.INVOICE_PROPS) if i in invoices else {},
                    billed[i] == {oid}) for i in sorted(invoices_of.get(oid, ()))]
        return ov.judge_order(own, object_id=oid, closed=closed, lines=got_lines,
                              invoices=got_inv, of_record=of_record)

    orders: dict[str, Order] = {}
    for thing in things:
        group = [r.object_id for r in thing.members]
        top = thing.rep.object_id
        order = so.order_status(state[m] for m in group)
        status, reason = order.cls, order.reason
        if order.cls != so.CLOSED:
            if any(fulfilled.get(m) is False for m in group):
                status, reason = so.UNKNOWN, "fulfilment_unsettled"
            elif any(state[t].cls == so.CLOSED or t in fulfilled
                     for t in lead_twins.get(top, ())):
                status, reason = so.UNKNOWN, "closed_in_unsettled_twin"
            elif order.cls == so.UNKNOWN:
                pass
            elif order.cls == so.DRAFT:
                status, reason = so.DRAFT, None
            elif not any(m in lined for m in group):
                status, reason = so.UNKNOWN, so.NO_LINES
        # Sage is the system of record for its orders: an order a Sage OE header carries
        # takes Sage's own complete code (1/2 still to ship, 3/4/5 complete) and its order
        # type (a quote is never an open order); the rule above stands for the rest
        basis, order_kind = "rule", None
        sage = next((m for m in group if any(so.word(r.get("value"))
                                             for r in props[m].get(so.SAGE_CODE, ()))), None)
        if sage is not None:
            typ = next((so.word(r.get("value")) for r in props[sage].get("sage_order_type", ())
                        if so.word(r.get("value"))), "")
            order_kind = SAGE_ORDER_TYPES.get(typ, "other") if typ else None
            sage_code = next(so.word(r.get("value")) for r in props[sage].get(so.SAGE_CODE, ())
                             if so.word(r.get("value")))
            if order_kind not in (None, "order"):
                status, reason, basis = so.CLOSED if order_kind == "quote" else so.UNKNOWN, \
                    f"sage_order_type_{typ}", "sage"
            elif sage_code in so.SAGE_WORDS:
                status, reason, basis = so.SAGE_WORDS[sage_code], None, "sage"
        wanted = so.requested_date([
            (props[m].get(so.DATE_PROP, ()),
             [r.get("value") for n in so.OWN_DAYS for r in props[m].get(n, ())],
             defaults.get(binding[m], ())) for m in group])
        of_record = order_currency(
            thing.members, [invoices[i] for m in group for i in sorted(invoices_of.get(m, ()))
                            if i in invoices], customer_of(thing.members))
        # valued from its copy of record (Sage's when it holds one: ``value_copies``)
        value = None
        for m in ov.value_copies(group):
            got = value_of(m, of_record)
            if value is None or (value.amount is None and got.amount is not None):
                value = got
            if got.amount is not None:
                break
        carrier = next((m for m in group if lines_of.get(m)), None)
        # everything the status and value were read from: value rows' records (their
        # versions), fulfilment records, lead twins and their lines and invoices
        read: dict[str, set[str]] = defaultdict(set)
        for obj in ([*value.rows, *value.check_rows] if value else ()):
            if obj.get("object_id") not in set(group):
                read[obj.get("object_id")].add(obj.get("l1_handle") or "*")
        for m in group:
            for a in fulfil_read.get(m, ()):
                read[a].add("*")
            for ln in lines_of.get(m, ()):
                read[ln]   # noqa: B018 (lines decide the status: their keys and ids)
            for inv in invoices_of.get(m, ()):
                read[inv]   # noqa: B018
        for t in lead_twins.get(top, ()):
            read[t].add("*")
        marks = {mk for m in group for mk in followed.get(m, ())}
        orders[top] = Order(thing, status, reason, wanted, value,
                            sorted(ln for ln in lines_of.get(carrier, ()) if ln in lines)
                            if carrier else [], found.get(carrier) if carrier else None, read,
                            marks, basis, order_kind, of_record.code, of_record.basis,
                            _cite_of(of_record.row))
        _activity(orders[top], group, props, lines, invoices, invoices_of,
                  [ship_days.get(sh) for m in group for sh in shipped_by.get(m, ())])
    # Build connected components of solid cross-system twin clusters (verified/reviewed/
    # corroborated SalesOrder.same_record_as, SalesOrder.erp_order, SalesOrder.bc_posted_as)
    # so any copy (Sage, Portal, FileMaker, BC) surfaces all linked systems and twin copies.
    twin_parent: dict[str, str] = {top: top for top in orders}
    twin_marks: dict[str, set[str]] = defaultdict(set)

    def _tfind(x: str) -> str:
        while twin_parent[x] != x:
            twin_parent[x] = twin_parent[twin_parent[x]]
            x = twin_parent[x]
        return x

    for ra, rb, m in solid_twin_edges:
        if ra in twin_parent and rb in twin_parent:
            fa, fb = _tfind(ra), _tfind(rb)
            if fa != fb:
                twin_parent[fa] = fb
            twin_marks[ra].add(m)
            twin_marks[rb].add(m)
    twin_groups: dict[str, list[str]] = defaultdict(list)
    for top in sorted(orders):
        twin_groups[_tfind(top)].append(top)
    solid_twins: dict[str, tuple[list[str], set[str]]] = {}
    for members in twin_groups.values():
        if len(members) > 1:
            gmarks = set().union(*(twin_marks.get(m, set()) for m in members))
            for top in members:
                solid_twins[top] = ([m for m in members if m != top], gmarks)
    return {"orders": orders, "lines": lines, "settle_days": settle_days_of(orders.values()),
            "solid_twins": solid_twins,
            "member_states": {oid: st.cls for oid, st in state.items()}}


def _activity(order: "Order", group: Sequence[str], props: Mapping[str, Any],
              lines: Mapping[str, Rec], invoices: Mapping[str, Rec],
              invoices_of: Mapping[str, set[str]],
              shipped: Iterable[dt.date | None] = ()) -> None:
    """What the records state of an order's progress, for ``open_state``: the quantity its
    lines still owe (only when EVERY line states one), the day it was ordered, the newest
    invoice billing it, and every day the records show work on it (``Order.activity``: its
    order dates, its invoices' and its shipments' dates). A record's last-modified stamp is
    no activity (a migration or a bulk edit touches hundreds of orders on one day), nor is
    a line's planned shipment date; mail is not read here (a message's date would carry the
    message's permission class into the order's state)."""
    stated = [lines[ln].cell("outstanding_quantity") for ln in order.lines if ln in lines]
    owed = [to_decimal(c.value) if c is not None else None for c in stated]
    order.outstanding = sum(owed, Decimal(0)) if owed and None not in owed else None
    days = [to_date(r.get("value")) for m in group for r in props[m].get("order_date", ())]
    order.ordered_on = min((d for d in days if d), default=None)
    billed = [to_date(invoices[i].cell("invoice_date").value) for m in group
              for i in invoices_of.get(m, ()) if i in invoices
              and invoices[i].cell("invoice_date") is not None]
    order.last_invoice = max((d for d in billed if d), default=None)
    order.activity = tuple(sorted({d for d in (*days, *billed, *shipped) if d}))


def _fill_order_customer_code(row: Row, customer: Thing | None) -> None:
    """``customer_code`` from the linked ``Customer`` entity's own code (its Sage/record
    system copy first). An order's own ``erp_code`` / ``fm_erp_code`` is the ERP order
    number the schema declares it (``so_number``), never a customer code: it stays on the
    order record with its origin and is not read into this column (12-09: a regex used to
    guess which of those values were customer codes by their shape)."""
    code_from_party(row, "customer_code", customer, PARTY_MERGE["Customer"].code_props)


def _order_row(rd: Reader, order: Order, things: Mapping[str, Thing],
               ordered_by: Mapping[str, list]) -> Row:
    thing = order.thing
    row = Row(thing)
    for oid, handles in order.reads.items():
        for h in handles or {""}:
            row.read_record(oid, h)
    row.marks |= order.link_marks
    fill(row, thing, "order_number", "order_number")
    fill(row, thing, "customer_po", "customer_po")
    customer = customer_link(row, thing, ordered_by, things, ORDER_RECORD_SYSTEM)
    add_chain(row, customer, customer_chains(rd))
    _fill_order_customer_code(row, customer)
    row.values["of_record"] = any(system_of(r.binding) == ORDER_RECORD_SYSTEM
                                  for r in thing.members)
    classify(row, rd, pilot=bc_only(thing.members), labels=("order_number", "customer_po"),
             parties=("customer",))
    return row


# the dates an order without an entered one of its own takes from the one submission that
# covers it: none stated, a source default, or the order's own day (an entry default)
CARRIED_FROM_COVER = ("no_required_date", "required_date_default")


def _order_covers(orders: Mapping[str, Order], things: Mapping[str, Thing],
                  ordered_by: Mapping[str, Sequence[tuple[str, str]]]) -> dict[str, list[str]]:
    """Covering order -> the orders its PO-range number covers (``operating.order_cover``:
    same one customer by settled links, the covered order's customer PO in the range)."""
    from operating import order_cover

    def value(thing: Thing, prop: str) -> Any:
        cell, _ = pick(thing, prop)
        return cell.value if cell is not None else None

    def customer(thing: Thing) -> str | None:
        ends = {things[e].rep.object_id for r in thing.members
                for e, _m in ordered_by.get(r.object_id, ()) if e in things}
        return ends.pop() if len(ends) == 1 else None
    return order_cover.covers((top, value(o.thing, "order_number"),
                               value(o.thing, "customer_po"), customer(o.thing))
                              for top, o in orders.items())


@view("sales_orders", "Every customer order once (Portal, FileMaker, Sage and BC copies of "
      "one order joined by settled identity links), its status by the one sales-order rule "
      "and its value by the one order-value rule (Sage zeroes invoiced headers, so a value "
      "may be derived from the invoices that bill it or its lines: value_basis says which).",
      [("order_number", "text", "order number"),
       ("customer", "text", "customer name (the ordering customer)"),
       ("customer_code", "text", "the ordering customer's own ERP code (every copy's joined "
        "with ' / ' where its copies differ); empty when no customer is linked (the order's "
        "own erp_code is its ERP order number, kept on the order record)"),
       ("customer_po", "text", "customer PO"),
       ("order_date", "date", "order date"),
       ("required_date", "date", "the date the customer asked for: SalesOrder.required_date "
        "of the copy whose source ranks first, kept as the source states it even when it "
        "equals the order day (see required_date_note); empty only when no copy states a "
        "usable date; when no copy holds an entered date, the one covering "
        "submission's (required_date_basis covered_by)"),
       ("required_date_note", "text", "a reading of required_date: required_date_own_day "
        "(the date is KEPT; it equals the order's own day, order_date or the day the record "
        "was written, which is often an entry default and sometimes a same-day order: the "
        "reader judges whether it is a promise), and, when required_date is empty, "
        "required_date_default (a day the source stamps on many orders at once), "
        "no_required_date, required_date_unreadable or required_date_disputed (two "
        "top-ranked copies state different days)"),
       ("required_date_basis", "text", "own: the order's own copies state required_date; "
        "covered_by: none of them holds an entered date, so it is the entered date of the "
        "one submission that covers the order (covered_by); empty when there is no date"),
       ("covers", "text", "for a submission numbered by a PO range (PO8735-43, 8811-8812, "
        "PO-008672/73): the order numbers of the same customer's orders whose customer PO "
        "is in the range (separate orders, never copies of it)"),
       ("covered_by", "text", "the order numbers of the submissions whose PO range covers "
        "this order's customer PO (same customer)"),
       ("covered_by_handle", "text", "the sales_orders row of the covering submission (join "
        "sales_orders on handle); empty when none or two cover it"),
       ("status", "text", "open, closed, draft or unknown (never guessed open)"),
       ("status_reason", "text", "why the status is unknown (or sage_order_type_<code>: "
        "a Sage quote or other non-order document)"),
       ("status_basis", "text", "sage: Sage's own order-complete code (1/2 open, 3/4/5 "
        "complete) for a Sage order; rule: the cross-system "
        "sales-order rule (Portal, FileMaker and BC copies)"),
       ("order_type", "text", "Sage order type: order, quote or other (empty: not a Sage "
        "order)"),
       ("days_late", "integer", "as_of - required_date in days, for status open orders "
        "with a required_date: arithmetic, no verdict (above 0: the date has passed, 0 or "
        "less: not yet reached); whether the order is really late is judged from the facts "
        "beside it (open_state, last_activity, invoices and shipments). Empty when the order "
        "is not open or has no required_date, and when required_date_note is required_date_own_day: "
        "the date equals the order day, so no lateness is asserted from it (read required_date and "
        "judge)"),
       ("open_state", "text", "for an open order, what its own records say is owed (a fact, "
        "never whether anyone is working it): outstanding (no line states nothing left to "
        "ship), nothing_outstanding (every line states nothing left to ship: the header is "
        "open, nothing is owed) or copy_of_record (held only outside Sage and the very order "
        "of record of the same customer and customer PO, one of each: the order of record is "
        "the one counted). Empty when the order is not open. No open order is hidden or "
        "called stale: how long it has been quiet is last_activity / days_since_activity"),
       ("undated", "boolean", "for an open order: true when it has no usable required date "
        "(required_date empty: required_date_note says why), so no days_late can be worked "
        "out; false when it has one; empty when the order is not open"),
       ("settle_days", "integer", "reference statistic, decides nothing: the days within "
        "which 99% of closed orders were fully invoiced after their order date (the build's "
        "own measure of all closed orders that state both; empty when too few do). Compare "
        "days_since_activity with it when judging whether an open order is still going"),
       ("last_activity", "date", "the newest day (up to as_of) the records show work on the "
        "order: its order date, the date of an invoice billing it or of a shipment shipping "
        "it (record edit stamps are not work)"),
       ("days_since_activity", "integer", "as_of - last_activity in days (empty when no "
        "dated activity): a fact for judging an old open order, never a cut"),
       ("value", "money", "the order's value (see value_basis)"),
       ("value_basis", "text", "source_total (its own total), invoices (sum of the invoices "
        "billing it, before tax) or order_lines (sum of its lines)"),
       ("value_note", "text", "why the order has no value"),
       ("salesperson", "text", "salesperson code"),
       ("line_count", "integer", "order lines (of the copy that holds them)"),
       ("as_of", "date", "the day days_late was computed"),
       ("of_record", "boolean", OF_RECORD_DOC),
       (COPY_OF_RECORD, "boolean", COPY_OF_RECORD_DOC),
       (ORDER_ENTRY_FORM, "boolean", ORDER_ENTRY_FORM_DOC),
       ("linked_systems", "text", "comma-separated sorted list of every system holding this "
        "order or a solid-linked (verified/reviewed/corroborated) cross-system twin copy "
        "(e.g. 'filemaker,portal,sage')"),
        ("linked_orders", "text", "summary of clustered and solid-linked cross-system twin copies "
         "in other systems (e.g. 'filemaker(closed), portal:SO-FM-57(closed)' or "
         "'filemaker(closed), sage:OR1000147779(closed)'), so cross-system copies, ERP numbers, "
         "and status disagreements are visible from any copy"),
       CHAIN_COL,
       handle_col("customer", f"the order's {ORDER_LINK} link")],
      reads=("SalesOrder", "SalesOrderLine", "SalesInvoice", "Shipment", "Customer"),
      memos=("customers", "sales_orders", "chains"), version=8, classed=True,
      grain=("order_number",))
def _sales_orders(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    rows = list(_sales_order_rows(rd, as_of))
    mark_copies(rows)
    yield from rows


def mark_copies(rows: Sequence[Row]) -> None:
    """An order only FileMaker, the Portal or BC hold that is the SAME order as an order of
    record is its copy: same customer, same customer PO, and that pair held by exactly one
    order of record and exactly one copy-only order (a generic PO such as "NA" or one held
    twice proves nothing; a FileMaker order-entry form beside that one order is no second
    order, it is ``order_entry_form``). Whatever its status the copy's ``copy_of_record`` is
    true (a count or sum over orders counts the order of record only, never both); an open
    copy's ``open_state`` is ``copy_of_record`` too. The order of record's records are read
    into both columns (their class). Measured 11-23: 21 of 100 open FileMaker-only and 31 of
    73 BC-only orders."""
    def key(row: Row) -> tuple[str, str] | None:
        po = _norm_name(row.values.get("customer_po"))
        owner = row.values.get("customer_handle")
        return (owner, po) if po and owner else None
    held: dict[tuple[str, str], tuple[list[Row], list[Row]]] = defaultdict(lambda: ([], []))
    for row in rows:
        form = not row.values.get("of_record") and list(row.systems) == ["filemaker"]
        row.values[ORDER_ENTRY_FORM] = form
        row.values[COPY_OF_RECORD] = False
        k = key(row)
        if k is not None:
            held[k][0 if row.values.get("of_record") else 1].append(row)
    for record, others in held.values():
        orders = [r for r in others if not r.values[ORDER_ENTRY_FORM]]
        copies = orders or others
        if len(record) != 1 or len(copies) != 1:
            continue
        copy = copies[0]
        copy.values[COPY_OF_RECORD] = True
        for oid in record[0].objects:
            copy.read_record(oid, "*", column=COPY_OF_RECORD)
        if copy.values.get("status") == "open" and copy.values.get("open_state") is not None:
            copy.values["open_state"] = "copy_of_record"
            for oid in record[0].objects:
                copy.read_record(oid, "*", column="open_state")
            copy.cites.pop("open_state", None)


def _sales_order_rows(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating import order_cover
    from operating import sales_order_status as so
    model = sales_orders_model(rd)
    customers, things = customer_things(rd)
    found = {r.object_id: r for o in model["orders"].values() for r in o.thing.members}
    ordered_by = rd.linked(ORDER_LINK, found, customers)
    cover = _order_covers(model["orders"], things, ordered_by)
    covering = order_cover.covered_by(cover)
    solid_twins = model.get("solid_twins") or {}
    member_states = model.get("member_states") or {}

    def number(top: str) -> str:
        cell, _ = pick(model["orders"][top].thing, "order_number")
        return str(cell.value) if cell is not None else ""

    def read_from(row: Row, top: str, column: str) -> None:
        for rec in model["orders"][top].thing.members:
            row.read_record(rec.object_id, "*", column=column)
    for top in sorted(model["orders"]):
        order = model["orders"][top]
        thing = order.thing
        row = _order_row(rd, order, things, ordered_by)
        # the covers link both ways: never an identity, each order its own row
        for column, them in (("covers", cover.get(top, ())),
                             ("covered_by", covering.get(top, ()))):
            row.values[column] = ", ".join(number(t) for t in them) or None
            for t in them:
                read_from(row, t, column)
        subs = covering.get(top, ())
        row.values["covered_by_handle"] = (_rep_handle(model["orders"][subs[0]].thing.rep)
                                           if len(subs) == 1 else None)
        if row.values["covered_by_handle"]:
            read_from(row, subs[0], "covered_by_handle")
        fill(row, thing, "order_date", "order_date", to_date)
        day = order.wanted.day if order.wanted is not None else None
        note = order.wanted.reason if order.wanted else None
        # a required date equal to the order's own day is KEPT (the source's stated date);
        # required_date_note says "required_date_own_day" as a reading (often an entry
        # default, sometimes a same-day order): the reader judges whether it is a promise
        wanted, basis = order.wanted, "own"
        if day is None and len(subs) == 1 and note in CARRIED_FROM_COVER:
            # no entered date of its own: the one covering submission's entered date (a
            # real request, not its own day nor a default) is the date the customer asked
            # for; two covering submissions, or none with a real date, carry nothing
            theirs = model["orders"][subs[0]].wanted
            if theirs is not None and theirs.day is not None and theirs.reason is None:
                wanted, basis, day, note = theirs, "covered_by", theirs.day, None
                read_from(row, subs[0], "required_date")
                read_from(row, subs[0], "required_date_basis")
        row.values["required_date"] = day
        row.values["required_date_note"] = note
        row.values["required_date_basis"] = basis if day is not None else None
        if day is not None and wanted.governing:
            first = wanted.governing[0]
            row.cites["required_date"] = [first["l1_handle"], first["field_path"]]
            if first.get("markings") not in (None, "", "[]"):
                row.col_marks["required_date"] = first["markings"]
        row.values["status"], row.values["status_reason"] = order.status, order.reason
        row.values["status_basis"], row.values["order_type"] = order.basis, order.order_type
        # the stated date is kept, but a date equal to the order's own day asserts no lateness
        # (days_late is the readers' "past a date the customer asked for"): the reader reads
        # required_date and required_date_note and judges the arithmetic itself
        row.values["days_late"] = ((as_of - day).days if day and order.status == "open"
                                   and note != so.OWN_DAY else None)
        row.derive("days_late", row, "required_date")
        row.values["open_state"] = open_state(order)
        # (as before, the state carries the row's class only: a measure filters on it)
        row.values["undated"] = (day is None) if order.status == "open" else None
        row.values["settle_days"] = model["settle_days"]
        active = last_activity(order, as_of)
        row.values["last_activity"] = active
        row.values["days_since_activity"] = (as_of - active).days if active else None
        row.derive("days_since_activity", row, "last_activity")
        value = order.value
        if value is not None and value.amount is not None:
            row.values["value"] = cents(value.amount)
            row.values["value_currency"] = value.currency
            first = value.rows[0] if value.rows else None
            if first is not None:
                row.cites["value"] = [first["l1_handle"], first["field_path"]]
            from operating.order_value import markings
            marks = markings(value.rows)
            if marks:
                row.col_marks["value"] = row.col_marks["value_currency"] = json.dumps(marks)
            row.values["value_basis"] = value.basis
            row.derive("value_basis", row, "value")
            if order.currency_from is not None and value.currency == order.currency and (
                    first is None or first.get("object_id") != order.currency_from[0]):
                # the currency of record was read from another record (an invoice, the
                # Sage copy, the customer): cited, and that record joins the column's class
                oid, handle, path = order.currency_from
                row.cites["value_currency"] = [handle, path]
                row.read_record(oid, handle, column="value_currency")
        else:
            row.values["value_note"] = value.reason if value is not None else "no_value"
        if fill(row, thing, "salesperson", "salesperson_code") is None:
            fill(row, thing, "salesperson", "sage_salesperson_code")
        row.values["line_count"] = len(order.lines)
        row.values["as_of"] = as_of
        all_sys = set(row.systems)
        peer_parts: list[str] = []
        rep_sys = system_of(thing.rep.binding)
        rep_num = row.values.get("order_number")
        for mrec in thing.members[1:]:
            msys = system_of(mrec.binding) or "other"
            mcell = mrec.cell("order_number")
            mnum = _text(mcell.value) if mcell is not None else None
            if msys != rep_sys or (mnum and mnum != rep_num):
                mstat = member_states.get(mrec.object_id, order.status)
                peer_parts.append(f"{msys}:{mnum}({mstat})" if mnum else f"{msys}({mstat})")
                row.read_record(mrec.object_id, "*", column="linked_systems")
                row.read_record(mrec.object_id, "*", column="linked_orders")
                if mcell is not None and mcell.marks not in ("", "[]"):
                    row.col_link_marks["linked_orders"].add(mcell.marks)
                for mk in thing.link_marks:
                    row.col_link_marks["linked_systems"].add(mk)
                    row.col_link_marks["linked_orders"].add(mk)
        twins_info = solid_twins.get(top)
        if twins_info:
            peer_tops, tmarks = twins_info
            for ptop in peer_tops:
                porder = model["orders"][ptop]
                psys = sorted({system_of(r.binding) for r in porder.thing.members if system_of(r.binding)})
                all_sys.update(psys)
                pcell, _ = pick(porder.thing, "order_number")
                pnum = str(pcell.value) if pcell is not None else ""
                sys_lbl = "/".join(psys) or "other"
                peer_parts.append(f"{sys_lbl}:{pnum}({porder.status})" if pnum else f"{sys_lbl}({porder.status})")
                read_from(row, ptop, "linked_systems")
                read_from(row, ptop, "linked_orders")
                if pcell is not None and pcell.marks not in ("", "[]"):
                    row.col_link_marks["linked_orders"].add(pcell.marks)
                for roid, rhandles in porder.reads.items():
                    for rh in rhandles or {""}:
                        row.read_record(roid, rh, column="linked_orders")
                for mk in porder.link_marks:
                    row.col_link_marks["linked_orders"].add(mk)
                for mk in porder.thing.link_marks:
                    row.col_link_marks["linked_systems"].add(mk)
                    row.col_link_marks["linked_orders"].add(mk)
            for mk in tmarks:
                row.col_link_marks["linked_systems"].add(mk)
                row.col_link_marks["linked_orders"].add(mk)
        row.values["linked_orders"] = ", ".join(sorted(dict.fromkeys(peer_parts))) or None
        row.values["linked_systems"] = ",".join(sorted(all_sys)) or None
        yield row


def _money_of_record(row: Row, column: str, cell: Cell | None, rec: Rec | None,
                     order: Order) -> None:
    """``money`` for a cell of a copy stating no currency: its amount in the order's
    currency of record (``Order.currency``, cited to the record it was read from); none
    known leaves the amount out."""
    amount = to_decimal(cell.num if cell is not None and cell.num is not None
                        else (cell.value if cell is not None else None))
    if amount is None or order.currency is None:
        row.read(None, column)
        row.read(None, column + "_currency")
        return
    row.read(cell, column, amount, rec=rec)
    row.values[column + "_currency"] = order.currency
    if order.currency_from is not None:
        oid, handle, path = order.currency_from
        row.cites[column + "_currency"] = [handle, path]
        row.read_record(oid, handle, column=column + "_currency")


@view("sales_order_lines", "The lines of every customer order once (the lines of the one "
      "copy of the order that holds them), with the order's number, customer PO, customer "
      "and status.",
      [("order_number", "text", "order number"),
       ("customer_po", "text", "the order's customer PO (sales_orders.customer_po)"),
       ("customer", "text", "customer name"),
       ("order_status", "text", "the order's status (sales_orders.status)"),
       ("order_date", "date", "order date"),
       ("item_code", "text", "canonical item code: the linked product's item_code (matching "
        "products.item_code and stock.item_code), falling back to the raw source line's item "
        "code when no linked product exists"),
       ("source_item_code", "text", "raw item code as stated on the source order line (e.g. "
        "Sage sage_item_code), preserved alongside canonical item_code"),
       ("item_name", "text", "item name (the linked product)"),
       ("description", "text", "line description"),
       ("ordered_quantity", "numeric", "quantity ordered"),
       ("shipped_quantity", "numeric", "quantity shipped"),
       ("outstanding_quantity", "numeric", "quantity still to ship as the source states it "
        "(not computed)"),
       ("uom", "text", "unit of measure"),
       ("unit_price", "money", "unit price"),
       ("line_amount", "money", "line amount: the line's own stated total, else ordered_quantity "
        "x unit_price less the line discount (order_value line rule); on closed Sage orders "
        "where ordered_quantity (origqty) was cancelled or short-shipped, compare with "
        "shipped_amount or sales_invoice_lines"),
       ("shipped_amount", "money", "actual shipped line value: shipped_quantity x unit_price "
        "less the line discount (0 when nothing shipped); use instead of line_amount on closed "
        "Sage lines where ordered_quantity (origqty) reflects clerical or cancelled quantities"),
       ("short_shipped", "boolean", "for a closed order whose line states both ordered_quantity "
        "and shipped_quantity (> 0 ordered): true when shipped_quantity < ordered_quantity "
        "(short-shipped, cancelled, or clerical origqty overstatement), false when shipped in "
        "full; null for non-closed orders or unstated quantities"),
       ("line_type", "text", "source line type"),
       ("of_record", "boolean", "the order's of_record (sales_orders.of_record)"),
       (COPY_OF_RECORD, "boolean", "the order's copy_of_record (sales_orders.copy_of_record): "
        "true, the line is a line of a copy of an order of record, whose own lines are "
        "counted"),
       (ORDER_ENTRY_FORM, "boolean", "the order's order_entry_form "
        "(sales_orders.order_entry_form)"), CHAIN_COL,
       ("order_handle", "text", "the sales_orders row it is a line of (join sales_orders "
        "on handle)"),
       ("customer_code", "text", "the order's customer_code (sales_orders)"),
       handle_col("customer", "its order's SalesOrder.ordered_by link (the order's "
                  "customer_handle)"),
       handle_col("product", f"the line's {ITEM_LINK} link: the key to join products and stock "
                  "on (item_code is also canonicalized from this linked product; raw ERP code "
                  "stays in source_item_code)")],
      reads=("SalesOrderLine", "SalesOrder", "Product", "Customer"),
      memos=("customers", "sales_orders", "products", "chains"), version=11, classed=True,
      grain=RECORD_GRAIN)
def _sales_order_lines(rd: Reader, as_of: dt.date) -> Iterator[Row]:
    from operating import order_value as ov
    model = sales_orders_model(rd)
    customers, things = customer_things(rd)
    found = {r.object_id: r for o in model["orders"].values() for r in o.thing.members}
    ordered_by = rd.linked(ORDER_LINK, found, customers)
    lines = model["lines"]
    products, pthings = product_things(rd)
    item_of = rd.linked(ITEM_LINK, lines, products)
    held = Counter(ln for o in model["orders"].values() for ln in o.lines)
    # every order's head, so a line of a copy of an order of record says so (``mark_copies``
    # pairs over all orders, those without lines too)
    heads = {top: _order_row(rd, order, things, ordered_by)
             for top, order in model["orders"].items()}
    mark_copies(list(heads.values()))
    for top in sorted(model["orders"]):
        order = model["orders"][top]
        if not order.lines:
            continue
        head = heads[top]
        odate = pick(order.thing, "order_date")
        carrier = order.carrier
        ocur = (carrier.cell("currency"), carrier) if carrier is not None else (None, None)
        code = to_currency(ocur[0].value) if ocur[0] is not None else None
        # lines of a copy stating no currency (CURRENCY_STATED_BY) are in the order's
        # currency of record, never in the one their own cells say
        stated = carrier is not None and system_of(carrier.binding) in CURRENCY_STATED_BY
        if not stated:
            code = order.currency
        for ln in order.lines:
            if held[ln] != 1:
                continue   # a line two orders hold: not one order's line (never twice)
            rec = lines[ln]
            lthing = Thing([rec])
            row = Row(lthing)
            row.inherit(head, (*((c, c) for c in ("order_number", "customer_po", "customer",
                                                  "customer_chain", "of_record",
                                                  COPY_OF_RECORD, ORDER_ENTRY_FORM,
                                                  "customer_handle", "customer_code")),
                               *CLASS_INHERIT))
            row.values["order_handle"] = head.handle
            row.values["order_status"] = order.status
            row.read(odate[0], "order_date", to_date(odate[0].value) if odate[0] else None,
                     rec=odate[1])
            raw_code = fill(row, lthing, "source_item_code", "sage_item_code")
            product = name_linked(row, item_of.get(ln, []), pthings, "item_code", "code")
            if product is not None and row.values.get("item_code") is None:
                # as it always read: a contested erp_code still lets the line's own Sage
                # code fill the column (it does not settle it)
                fill(row, product, "item_code", "erp_code", settle=False)
            if row.values.get("item_code") is None and raw_code is not None:
                fill(row, lthing, "item_code", "sage_item_code")
            party_handle(row, "product", product)
            if product is not None:
                fill(row, product, "item_name", "name", settle=False)
            else:
                row.values["item_name"] = None
            fill(row, lthing, "description", "description")
            for column in ("ordered_quantity", "shipped_quantity", "outstanding_quantity"):
                fill(row, lthing, column, column, to_decimal)
            if fill(row, lthing, "uom", "uom") is None:
                qcell, qrec = pick(lthing, "ordered_quantity")
                unit_val = _text(qcell.unit) if qcell is not None and qcell.unit else None
                if unit_val is not None and qcell is not None:
                    row.read(qcell, "uom", unit_val.upper(), rec=qrec)
            cell, crec = pick(lthing, "unit_price")
            if stated:
                money(row, "unit_price", cell, crec, ocur)
            else:
                _money_of_record(row, "unit_price", cell, crec, order)
            # priced by the one order-value rule; the cell's currency, else its order's
            cur_fn = ((lambda r: to_currency(r.get("currency")) or code)
                      if stated else (lambda r: code))
            got = ov._line_amount(rec.rows(ov.LINE_PROPS), cur_fn)
            if isinstance(got, tuple) and got[1] is not None:
                amount, cur, used = got
                row.values["line_amount"], row.values["line_amount_currency"] = cents(amount), cur
                row.cites["line_amount"] = [used[0]["l1_handle"], used[0]["field_path"]]
                if not stated and order.currency_from is not None:
                    oid, handle, path = order.currency_from
                    row.cites["line_amount_currency"] = [handle, path]
                    row.read_record(oid, handle, column="line_amount_currency")
                marks = sorted({m for u in used for m in json.loads(u["markings"] or "[]")})
                if marks:
                    row.col_marks["line_amount"] = json.dumps(marks)
            sgot = (None if row.values.get("shipped_quantity") is None
                    and row.values.get("unit_price") is None
                    else ov._shipped_line_amount(rec.rows(ov.SHIPPED_LINE_PROPS), cur_fn))
            if isinstance(sgot, tuple) and sgot[1] is not None:
                samount, scur, sused = sgot
                row.values["shipped_amount"] = cents(samount)
                row.values["shipped_amount_currency"] = scur
                row.cites["shipped_amount"] = [sused[0]["l1_handle"], sused[0]["field_path"]]
                if not stated and order.currency_from is not None:
                    oid, handle, path = order.currency_from
                    row.cites["shipped_amount_currency"] = [handle, path]
                    row.read_record(oid, handle, column="shipped_amount_currency")
                smarks = sorted({m for u in sused for m in json.loads(u["markings"] or "[]")})
                if smarks:
                    row.col_marks["shipped_amount"] = json.dumps(smarks)
            else:
                row.values["shipped_amount"] = row.values["shipped_amount_currency"] = None
            oq = row.values.get("ordered_quantity")
            sq = row.values.get("shipped_quantity")
            if order.status == "closed" and oq is not None and sq is not None and oq > 0:
                row.values["short_shipped"] = sq < oq
                row.derive("short_shipped", row, "ordered_quantity")
                row.derive("short_shipped", row, "shipped_quantity")
            else:
                row.values["short_shipped"] = None
            fill(row, lthing, "line_type", "line_type")
            yield row


import sys as _sys
if __name__ == "__main__":
    _sys.modules.setdefault("operating.pg.business_views", _sys.modules[__name__])

_registering = False


def _register_submodules() -> None:
    """Import every business-view submodule once its prerequisites have finished loading so
    importing any submodule or running ``python3 -m operating.pg.business_views`` in any
    order never fails with a circular-import error."""
    global _registering, _supply, _ar, _shipments, _chain, _chain_extra, _production, _operations, _inventory, _sage, _work, _staff, _comms, _parties
    if _registering:
        return
    _registering = True
    try:
        # The products, batches, stock and purchasing views (their own module, registered here
        # in this order after the sales views); their names stay readable as this module's.
        from operating.pg import business_views_supply as _supply  # noqa: E402,F401
        if not hasattr(_supply, "PO_PROPS"):
            return
        # every Sage AR document with its paid date (receivables of a past day)
        from operating.pg import business_views_ar as _ar  # noqa: E402,F401
        if "receivable_documents" not in VIEWS:
            return
        # typed customer shipments with linked sales order required_date and on_time verdict
        from operating.pg import business_views_shipments as _shipments  # noqa: E402,F401
        if "shipments" not in VIEWS:
            return
        # typed supply-chain views: receipts, assembly_orders, lots (PLAN-A18 Part 2)
        from operating.pg import business_views_chain as _chain  # noqa: E402,F401
        if not hasattr(_chain, "_single_linked"):
            return
        # typed chain views Part 3: receipt_lines, quotes, freight_bills (PLAN-A18 Part 3)
        from operating.pg import business_views_chain_extra as _chain_extra  # noqa: E402,F401
        if not hasattr(_chain_extra, "_freight_bills"):
            return
        # production and QC: batch material usage, formulation versions and ingredients,
        # raw-material specs, R&D samples (the Portal relations served since 2026-12-04)
        from operating.pg import business_views_production as _production  # noqa: E402,F401
        if "rd_samples" not in VIEWS:
            return
        # projects, selling prices, warehouse scans and bin stock (step B2a's relations)
        from operating.pg import business_views_operations as _operations  # noqa: E402,F401
        if "bin_stock" not in VIEWS:
            return
        # stock over time: FileMaker's ledgers and monthly counts, Portal lots, Sage IC (step C)
        from operating.pg import business_views_inventory as _inventory  # noqa: E402,F401
        if "item_stock_by_location" not in VIEWS:
            return
        # Sage sales history, purchase invoices and bills of materials (step D)
        from operating.pg import business_views_sage as _sage  # noqa: E402,F401
        if "bom_components" not in VIEWS:
            return
        # first-class SharePoint list items & Mission Control / Planner work items (Wave 26B)
        from operating.pg import business_views_work as _work  # noqa: E402,F401
        if "sharepoint_list_items" not in VIEWS or "mission_control_items" not in VIEWS:
            return
        # the org chart (staff), read from the org capture's store beside the staff Persons
        from operating.pg import business_staff as _staff  # noqa: E402,F401
        # registered last, after the business views of their rank (stale_views orders them so):
        # the communications tables (emails, Teams, meetings, documents) register into VIEWS too
        from operating.pg import business_comms as _comms  # noqa: E402,F401
        # the company (party) and chain columns of the customer views (contract C7)
        from operating.pg import parties as _parties  # noqa: E402
        _parties.declare_columns(VIEWS)
    finally:
        _registering = False


_register_submodules()


def product_things(rd: Reader) -> tuple[dict[str, Rec], dict[str, Thing]]:
    return _supply.product_things(rd)


def __getattr__(name: str) -> Any:
    return getattr(_supply, name)


# --------------------------------------------------------------------------- build

def columns(v: View) -> list[tuple[str, str]]:
    return [(c.name, SQL_TYPES[c.kind]) for c in v.cols] + list(COMMON)


def _ddl(v: View, table: str, *, unlogged: bool = False) -> str:
    """``unlogged``: a build's staging table (``_next``), which writes no WAL: only the rows
    that differ reach the served table (``business_views_access.apply_changed``)."""
    cols = ", ".join(f'"{n}" {t}' for n, t in columns(v))
    return f"CREATE {'UNLOGGED ' if unlogged else ''}TABLE {SCHEMA}.{table} ({cols})"


from operating.pg.business_views_measures import (  # noqa: E402,F401  (split out for size)
    _measure_values, _stale_measure_views)
from operating.pg.business_views_access import (  # noqa: E402,F401  (split out for size)
    _indexes, access_ids, access_pattern, build_many, build_view, col_class_ids,
    excluded_objects, feed_head, stale_views, sweep_leftovers)


def _guarded_views() -> Any:
    """plx.sql's guarded-view module (``operating.pg.sql_views``: drop/create the
    security-barrier view over one built table, for whichever schema is built), or None
    where it is not installed in this tree."""
    import importlib.util
    if importlib.util.find_spec("operating.pg.sql_views") is None:
        return None
    from operating.pg import sql_views
    return sql_views


def dependent_views(write: Any, name: str) -> list[str]:
    """Views (any schema) whose definition reads ``<SCHEMA>.<name>``."""
    got = write.execute(
        "SELECT DISTINCT vn.nspname || '.' || vc.relname FROM pg_depend d "
        "JOIN pg_rewrite r ON r.oid = d.objid JOIN pg_class vc ON vc.oid = r.ev_class "
        "JOIN pg_namespace vn ON vn.oid = vc.relnamespace "
        "WHERE d.classid = 'pg_rewrite'::regclass AND d.refobjid = to_regclass(%s) "
        "AND vc.oid <> d.refobjid ORDER BY 1", (f"{SCHEMA}.{name}",)).fetchall()
    return [r[0] for r in got]


def today() -> dt.date:
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo(BUSINESS_TZ)).date()


STAMP_SQL = (
    "SELECT (SELECT max(v.ver) FROM object_versions v), (SELECT max(l.rowid) FROM link_rows l), "
    "(SELECT count(*) FROM object_removals), "
    "(SELECT count(*) FROM objects WHERE missing_from_source_since IS NOT NULL)")
REFRESH_LOCK = 41041   # pg advisory lock key: one refresh at a time
# A build is a batch job reading whole record types: a read may take minutes on a loaded
# box (the served API's 120 s per statement would stop it); still bounded.
BUILD_STATEMENT_MS = 30 * 60 * 1000


def stamp(conn: Any) -> str:
    """What the views were built from: the newest version and link and the removals the
    store holds (a delta that adds, changes or removes records moves it)."""
    row = conn.execute(STAMP_SQL).fetchone()
    return "data:" + "/".join(str(x) for x in row)


def _notify_ready(heartbeat: Any, vs: Any) -> None:
    """Send ``READY=1`` on early-skip exits so systemd ``Type=notify`` units exit
    ``0/SUCCESS`` instead of ``FAILED (Result=protocol)`` without spawning a thread."""
    if heartbeat is None:
        return
    ready_fn = getattr(heartbeat, "ready", None)
    if callable(ready_fn):
        ready_fn()
        return
    env = getattr(heartbeat, "_env", None)
    vs.notify("READY=1", env if env is not None else os.environ)


def refresh(dsn: str, *, schema: Any = None, as_of: dt.date | None = None,
            force: bool = False, heartbeat: Any = None) -> dict[str, Any]:
    """Rebuild the views whose inputs moved since they were built (``stale_views``: the
    change feed's rows of the types a view reads, else the store ``stamp``) or that are
    missing or were built on another day (aging and lateness are by day); else nothing.
    One refresh at a time (an advisory lock); before migration 0041 it does
    nothing (``skipped``).

    Each view on its own (``view_state``, migration 0060; speed specs P2 + P6): a view that
    fails keeps its old table and is recorded with its reason and class; the other views are
    built all the same and the run returns normally, listing it under ``failed``
    (``all_failed`` when every view it tried failed: the caller exits 1). The same failure
    twice holds the view (``quarantined``). Without migration 0060 there is nowhere to
    record a failure, so the run raises after every view was tried. ``heartbeat``
    (``view_state.Heartbeat``) is told each step."""
    import psycopg
    from operating.pg.sqlite_compat import PgCompatConnection
    from operating.pg import view_state as vs
    when = as_of or today()
    with psycopg.connect(dsn, autocommit=True) as meta:
        if meta.execute(f"SELECT to_regclass('{SCHEMA}.state')").fetchone()[0] is None:
            _notify_ready(heartbeat, vs)
            return {"skipped": "migration 0041_business_views not applied"}
        if not meta.execute("SELECT pg_try_advisory_lock(%s)", (REFRESH_LOCK,)).fetchone()[0]:
            _notify_ready(heartbeat, vs)
            return {"skipped": "another refresh is running"}
        try:
            if heartbeat is not None:
                heartbeat.start()   # READY once the lock is held (speed specs P2)
            return _refresh_locked(dsn, meta, schema, when, force, heartbeat, vs,
                                   PgCompatConnection, psycopg)
        finally:
            meta.execute("SELECT pg_advisory_unlock(%s)", (REFRESH_LOCK,))


def _refresh_locked(dsn: str, meta: Any, schema: Any, when: dt.date, force: bool,
                    heartbeat: Any, vs: Any, PgCompatConnection: Any, psycopg: Any
                    ) -> dict[str, Any]:
    """``refresh`` under its lock (its doc)."""
    conn = PgCompatConnection(dsn)
    try:
        now = stamp(conn)
    finally:
        conn.close()
    swept = sweep_leftovers(meta)
    from operating.pg import business_views_code as code
    adopted = code.adopt(meta, SCHEMA, VIEWS)   # built before fingerprints: no rebuild
    recoded = code.code_changed(meta, SCHEMA, VIEWS)
    judged: dict[str, Any] = {}   # read views changed: kept or rebuilt by their probes
    stale = stale_views(meta, VIEWS, now, when, force, said=judged)
    from operating.pg import parties
    party_found = parties.lookup(meta)   # {} until the parties are built (migration 0066)
    party_digest = parties.digest(party_found) if party_found else None
    if party_found and not force:   # a view built under other parties is built again
        stale = parties.stale_with_parties(meta, stale)
    # a comms view whose print is not the code's is never rebuilt whole here (speed specs P4:
    # that is a Spark train); its old rows keep serving and keep their in-place updates
    train = [] if force else code.needs_train(meta, SCHEMA, VIEWS)
    tracked = vs.ready(meta, SCHEMA)
    prints = {n: code.fingerprint(v) for n, v in VIEWS.items()} if tracked else {}
    out: dict[str, Any] = {}
    guarded = _guarded_views()   # the Ask's comms views as this code reads them (``follow``)
    layout = guarded.follow_reported(dsn, schema) if guarded is not None else None
    if layout:
        out["layout"] = layout
    failures: dict[str, str] = {}
    attempted: list[str] = []
    remade: list[str] = []   # views whose rows were made again: their health is measured
    if tracked and not force:
        from operating import disk_budget
        stale, held = vs.runnable(meta, SCHEMA, stale, prints,
                                  available_gb=lambda: disk_budget.status()["available_gb"])
        if held:
            out["quarantined"] = held
    else:
        held = {}
    built_views = {r[0] for r in meta.execute(f"SELECT view FROM {SCHEMA}.state")}
    checked_at, head = dt.datetime.now(dt.timezone.utc), feed_head(meta)
    if tracked:   # nothing they read moved: current as of this check
        vs.ok(meta, SCHEMA, [n for n in VIEWS if n not in stale and n not in held
                             and n in built_views], watermark=head, at=checked_at,
              trains=train)

    def step(phase: str, views: Sequence[str]) -> None:
        attempted.extend(v for v in views if v in VIEWS)
        if heartbeat is not None:
            heartbeat.step(phase, views)

    def done(names: Sequence[str], at: dt.datetime, mark: Any) -> None:
        good = [n for n in names if n not in failures]
        remade.extend(good)
        if heartbeat is not None:
            heartbeat.moved()
        if tracked:
            took = dict(meta.execute(f"SELECT view, seconds FROM {SCHEMA}.state "
                                     "WHERE view = ANY(%s)", (good,)).fetchall()) if good else {}
            vs.ok(meta, SCHEMA, good, watermark=mark, versions=prints, seconds=took, at=at,
                  trains=train)
        parties.record(meta, good, party_digest)

    # a comms table built before moves by its changed records only, in place
    marks = {row[0]: (row[1] if isinstance(row[1], dict) else json.loads(row[1] or
                                                                       "{}")).get("marks")
             for row in meta.execute(f"SELECT view, notes FROM {SCHEMA}.state")}
    changed = [n for n in stale if not force and VIEWS[n].fill and marks.get(n)]
    stale = [n for n in stale if n not in changed and n not in train]
    if changed:
        from operating.pg import business_comms
        out["updated"] = []
        with psycopg.connect(dsn, autocommit=True) as write:
            write.execute(f"SET statement_timeout = {BUILD_STATEMENT_MS}")
            for n in changed:
                at, mark = dt.datetime.now(dt.timezone.utc), feed_head(meta)
                step(f"update {n}", [n])
                try:
                    out["updated"].append(business_comms.refresh_changed(
                        write, n, marks[n], digest=now))
                    from operating.pg import business_views_access as access
                    if access.changed(out["updated"][-1]):   # its readers follow it
                        write.execute(f"UPDATE {SCHEMA}.state SET notes = notes || %s::jsonb "
                                      "WHERE view = %s", (json.dumps({
                                          access.CHANGED_AT_NOTE: dt.datetime.now(
                                              dt.timezone.utc).isoformat()}), n))
                except Exception as exc:  # noqa: BLE001 - recorded per view, the rest go on
                    failures[n] = f"{type(exc).__name__}: {str(exc)}"
                done([n], at, mark)
    out.update(judged)
    if swept:
        out["swept"] = swept
    if adopted:
        out["code_recorded"] = adopted
    if recoded:
        out["code_changed"] = recoded
    if train:   # said in the run, in view_state and as an alarm until the train swaps
        out["needs_train"] = train
    if stale:
        # side by side (``business_views_parallel``): 29 min one after the other
        from operating.pg import business_views_parallel as parallel
        seconds = dict(meta.execute(f"SELECT view, seconds FROM {SCHEMA}.state"))
        peaks = {v: int(p) for v, p in meta.execute(
            f"SELECT view, notes->>'{parallel.PEAK_NOTE}' FROM {SCHEMA}.state")
            if p is not None and str(p).isdigit()}
        # the order views first, and the precomputed order pages made from them at
        # once (the door serves a page only while it is as new as these views: made
        # at the end of the whole refresh they were stale most of the time); the
        # other views then; a view that fails never stops another (``view_state``)
        from operating.pg import record_pages
        first = [n for n in stale if n in record_pages.SOURCES]
        rest = [n for n in stale if n not in first]
        built: list[Any] = []
        # each link type read once for the whole refresh, by whichever process asks first
        # (``link_share``); every view's feed mark is taken before the folder is made
        from operating.pg import link_share
        with link_share.run() as folder:
            seen = feed_head(meta)
            for group in (first, rest):
                if not group:
                    continue
                at, mark = dt.datetime.now(dt.timezone.utc), feed_head(meta)
                step(f"build {', '.join(group)}", group)
                try:
                    got, errors = parallel.build(dsn, group, schema=schema, as_of=when,
                                                 digest=now, seconds=seconds, peaks=peaks,
                                                 link_folder=folder if seen is not None
                                                 else None, seen=seen)
                except Exception as exc:  # noqa: BLE001 - the whole call failed: each did
                    got, errors = [], {n: f"{type(exc).__name__}: {str(exc)}"
                                       for n in group}
                built += got
                failures.update(errors)
                for g in got:   # a build that waited for its turn is not current
                    if isinstance(g, dict) and g.get("paused") and g.get("view") in group:
                        failures.setdefault(g["view"], f"BuildPaused: {g['paused']}")
                done(group, at, mark)
                # the record pages of the families whose views were built now
                if any(n in record_pages.SOURCES and n not in failures for n in group):
                    pages = _follow(meta, vs, tracked, failures, "record_page_items", step,
                                    lambda: record_pages.follow(dsn))
                    if pages:
                        key = "record_pages_early" if group is first else "record_pages"
                        out[key] = pages

        def rebuild(names: list[str]) -> dict[str, str]:
            """The link settle's second build of ``names``: its own link folder and feed mark
            (the store moved since the first), recorded like any build of the run."""
            with link_share.run() as again:
                seen_now = feed_head(meta)
                at, mark = dt.datetime.now(dt.timezone.utc), seen_now
                step(f"settle {', '.join(names)}", names)
                try:
                    got, errors = parallel.build(dsn, names, schema=schema, as_of=when,
                                                 digest=stamp_now(), seconds=seconds,
                                                 peaks=peaks, link_folder=again if seen_now
                                                 is not None else None, seen=seen_now)
                except Exception as exc:  # noqa: BLE001 - each view's old table kept, said
                    got, errors = [], {n: f"{type(exc).__name__}: {str(exc)}" for n in names}
                built.extend(got)
                failures.update(errors)
                done(names, at, mark)
                if any(n in record_pages.SOURCES and n not in errors for n in names):
                    pages = _follow(meta, vs, tracked, failures, "record_page_items", step,
                                    lambda: record_pages.follow(dsn))
                    if pages:
                        out["record_pages_settled"] = pages
                return errors

        def stamp_now() -> str:
            c = PgCompatConnection(dsn)
            try:
                return stamp(c)
            finally:
                c.close()
        # views read at different times of the run may name different versions of one
        # record: the links between them are settled (``business_views_skew``)
        from operating.pg import business_views_skew as skew
        try:
            settled = skew.settle(meta, SCHEMA, VIEWS,
                                  [g["view"] for g in built if isinstance(g, dict)
                                   and g.get("view") in VIEWS and g["view"] not in failures],
                                  rebuild)
        except Exception as exc:  # noqa: BLE001 - the views are built; said, run goes on
            settled = {"check_failed": f"{type(exc).__name__}: {exc}"}
        if settled:
            out["link_skew"] = settled
            if settled.get("left") or settled.get("check_failed") or settled.get("failed"):
                print(json.dumps({"link_skew": settled}, default=str), file=sys.stderr,
                      flush=True)
        out["built"] = built
    hard = {n: r for n, r in failures.items() if not r.startswith("BuildPaused: ")}
    if hard and not tracked:   # nowhere to record them: the run fails, after every view
        from operating.pg.view_state import ViewsFailed
        raise ViewsFailed(hard)
    # Refresh pre-summed measures and daily AR snapshots immediately after views complete
    # (before slower generic/record_pages/column_health followers) and also catch up any
    # views whose biz.measure_values rows lag behind biz.state.built_at or are missing.
    measure_views = sorted(set(remade) | _stale_measure_views(meta))
    if measure_views:
        _measure_values(dsn, meta, measure_views, out)
    # daily snapshots (AR balances + PO values): lightweight upserts when tables exist
    from operating.pg import po_value_snapshots
    po_value_snapshots.refresh_snapshots(meta, SCHEMA, remade, when, out)
    # the number columns' indexes, on every refresh (also when nothing was stale:
    # a table in place before them gets them so; never in ``build``/``build_view``,
    # whose code the views' fingerprints hash: a change there rebuilds every table)
    # the search's number indexes only speed it up: a failure here never stops the
    # refresh (the generic records still follow), it is reported and retried next run
    try:
        with psycopg.connect(dsn, autocommit=True) as write:
            write.execute(f"SET statement_timeout = {BUILD_STATEMENT_MS}")
            made = _number_indexes(write)
    except psycopg.Error as exc:
        made = []
        out["number_indexes_failed"] = f"{type(exc).__name__}: {exc}"
    if made:
        out["number_indexes"] = made
    # records/record_links follow in their own job (plx-generic-records.service,
    # ``generic_records.follow_run``), never here: 12-06..12-11 that follower, run inside this
    # refresh under its lock, took hours over five days of changes and 42 views fell behind
    if "record_pages" not in out and "record_pages_early" not in out:
        from operating.pg import record_pages   # the precomputed pages, once built
        pages = _follow(meta, vs, tracked, failures, "record_page_items", step,
                        lambda: record_pages.follow(dsn))
        if pages:
            out["record_pages"] = pages
    # which messages name which record (the record pages' linked mail and files), once a
    # first deliberate build made it: the difference applied when a view it reads moved
    from operating.pg import record_comms
    linked = _follow(meta, vs, tracked, failures, "record_comms", step,
                     lambda: record_comms.follow(dsn))
    if linked:
        out["record_comms"] = linked
    # the companies (parties) over the customer and supplier rows made now: the views that
    # carry them are rebuilt at the next refresh when what they carry changed
    if {"customers", "suppliers"} & set(remade) or _parties_unbuilt(meta):
        try:
            out["parties"] = {k: v for k, v in parties.build(dsn).items()
                              if not k.startswith("_")}
        except Exception as exc:  # noqa: BLE001 - said; the customer views carry NULL until built
            out["parties_failed"] = f"{type(exc).__name__}: {exc}"
            print(json.dumps({"parties_failed": out["parties_failed"]}), file=sys.stderr,
                  flush=True)
    if tracked:
        vs.seen(meta, SCHEMA, vs.live_newest(meta))
        from operating.pg import column_health
        unmeasured = {r[0] for r in meta.execute(
            f"SELECT s.view FROM {SCHEMA}.state s WHERE NOT EXISTS (SELECT 1 FROM "
            f"{SCHEMA}.column_health h WHERE h.view = s.view)")} & set(VIEWS)
        todo = [n for n in VIEWS if n in set(remade) | unmeasured]
        step("column health", [])
        try:   # a health reading never stops the refresh: said in its output and the journal
            out["column_health"] = column_health.measure(
                meta, SCHEMA, todo, [n for n in todo if VIEWS[n].fill is not None],
                grains={n: VIEWS[n].grain for n in todo})
        except Exception as exc:  # noqa: BLE001 - reported, the views are built
            out["column_health_failed"] = f"{type(exc).__name__}: {exc}"
            print(json.dumps({"column_health_failed": out["column_health_failed"]}),
                  file=sys.stderr, flush=True)
    if train and tracked:   # after their in-place updates (``ok``) so the mark stays
        built_by = {n: code.recorded(notes) for n, notes in meta.execute(
            f"SELECT view, notes FROM {SCHEMA}.state WHERE view = ANY(%s)", (train,))}
        for n in train:   # the print its table was built by, never the code's
            vs.needs_train(meta, SCHEMA, n, version=built_by.get(n))
    try:   # every view the measure registry and the Ask catalog name must exist
        from operating.pg import named_views
        gone = named_views.report(meta, SCHEMA)
        if gone:
            out["views_named_missing"] = gone
    except Exception as exc:  # noqa: BLE001 - said in the output; the ops alarm also checks
        out["views_named_check_failed"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"views_named_check_failed": out["views_named_check_failed"]}),
              file=sys.stderr, flush=True)
    if failures and tracked:
        out["failed"] = {n: {"reason": r, **vs.failed(meta, SCHEMA, n, r, version=prints.get(n))}
                         for n, r in failures.items() if not r.startswith("BuildPaused: ")}
        tried = set(attempted)
        out["all_failed"] = bool(tried) and tried <= set(failures)
        print(json.dumps({"views_failed": out["failed"]}, default=str), file=sys.stderr,
              flush=True)
    return out or {"fresh": now}


def _parties_unbuilt(meta: Any) -> bool:
    """Whether the party tables exist (migration 0066) and hold nothing yet."""
    if meta.execute("SELECT to_regclass('biz.party_members')").fetchone()[0] is None:
        return False
    return meta.execute("SELECT NOT EXISTS (SELECT 1 FROM biz.party_members)").fetchone()[0]


def _follow(meta: Any, vs: Any, tracked: bool, failures: dict[str, str], name: str,
            step: Any, run: Any) -> Any:
    """One follower of the views (generic records, the record pages): its failure is
    recorded under ``name`` like a view's, and never stops the refresh."""
    at = dt.datetime.now(dt.timezone.utc)
    step(f"follow {name}", [])
    try:
        got = run()
    except Exception as exc:  # noqa: BLE001 - recorded under its name, the refresh goes on
        failures[name] = f"{type(exc).__name__}: {str(exc)}"
        return None
    if tracked:
        vs.ok(meta, SCHEMA, [name], watermark=None, at=at)
    return got


MIGRATION = os.path.join(os.path.dirname(__file__), "migrations", "0041_business_views.sql")


def ensure_scratch_schema(write: Any) -> None:
    """A scratch schema (``PLX_BIZ_SCHEMA`` other than ``biz``) gets migration 0041's DDL
    with its own name: the same state table and reader grants; the served ``biz`` schema
    is only ever made by the migration."""
    if SCHEMA == SERVED_SCHEMA:
        raise ValueError("the served schema biz is made by migration 0041, not here")
    with open(MIGRATION, encoding="utf-8") as fh:
        ddl = fh.read()
    # one at a time (side-by-side builds each ensure it: their GRANTs on the one schema
    # failed "tuple concurrently updated"), the lock released with the transaction
    with write.transaction():
        write.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"ensure {SCHEMA}",))
        write.execute(re.sub(r"\bbiz\b", SCHEMA, ddl))
        from operating.pg import row_hashes
        row_hashes.ensure(write, SCHEMA)   # migration 0138's table, in the scratch schema


def drop_scratch_schema(dsn: str) -> str:
    """Drop the scratch schema (after a benchmark); never the served one."""
    import psycopg
    if SCHEMA == SERVED_SCHEMA:
        raise ValueError("refusing to drop the served schema biz (PLX_BIZ_SCHEMA is unset)")
    with psycopg.connect(dsn, autocommit=True) as write:
        write.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    return SCHEMA


def build(dsn: str, names: Sequence[str] | None = None, *, schema: Any = None,
          as_of: dt.date | None = None, digest: str | None = None) -> list[dict[str, Any]]:
    out, failed = build_many(dsn, names, schema=schema, as_of=as_of, digest=digest)
    if failed:
        raise RuntimeError("views not built (old tables kept): " + "; ".join(
            f"{n}: {r[:200]}" for n, r in failed.items()))
    return out


def _number_indexes(write: Any) -> list[str]:
    """The number columns' bytewise indexes on the tables in place (``number_indexes``)."""
    from operating.pg import number_indexes
    return number_indexes.ensure(write, SCHEMA, VIEWS, NUMBER_COLS)


LINEAGE_DOC = ("every row's source records (object ids, systems, citations) are in "
               "lineage (join on view and handle); the raw records stay reachable, so a "
               "derived column's definition can be checked or replaced")


def dictionary() -> dict[str, Any]:
    """The data dictionary, generated from the view specs (with C2 cross-view twins)."""
    from operating.pg import business_views_twins as twins
    return {name: {"about": v.doc, "sources": list(v.reads), "lineage": LINEAGE_DOC,
                   "grain": list(v.grain), **twins.describe_view(name),
                   "columns": {c.name: f"{c.kind}: {c.doc}" for c in v.cols}}
            for name, v in listed().items()}


def listed() -> dict[str, View]:
    """The views a reader's queries may name (``View.listed``)."""
    return {name: v for name, v in VIEWS.items() if v.listed}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="business_views")
    ap.add_argument("command", choices=("build", "refresh", "status", "dictionary",
                                           "drop-scratch"))
    ap.add_argument("--view", action="append")
    ap.add_argument("--dsn")
    ap.add_argument("--force", action="store_true", help="refresh: rebuild every view")
    args = ap.parse_args(argv)
    if args.command == "dictionary":
        print(json.dumps(dictionary(), indent=1))
        return 0
    from operating.pg import config
    dsn = args.dsn or config.dsn()
    if args.command == "drop-scratch":
        print(json.dumps({"dropped": drop_scratch_schema(dsn)}))
        return 0
    if args.command == "status":
        import psycopg
        with psycopg.connect(dsn) as c:
            for row in c.execute(f"SELECT view, built_at, rows, seconds FROM {SCHEMA}.state "
                                 "ORDER BY view"):
                print(*row)
        return 0
    # full speed (No nice on a build); the unit bounds memory, the build its disk
    _stop_on_term()
    if args.command == "refresh":
        from operating.pg import view_state
        heartbeat = _heartbeat(dsn)
        try:
            got = refresh(dsn, force=args.force, heartbeat=heartbeat)
        finally:
            heartbeat.stop()
        print(json.dumps(got, default=str))
        if not got.get("all_failed") and not got.get("skipped"):
            state_dir = os.environ.get("PLX_INGEST_STATE") or os.environ.get("PLX_STATE_DIR")
            if state_dir:
                from operating.ops_alarms_timers import record_unit_ok
                record_unit_ok(state_dir, "plx-business-views.service")
        return 1 if got.get("all_failed") else 0
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as meta:   # one build at a time, as refresh
        if not meta.execute("SELECT pg_try_advisory_lock(%s)", (REFRESH_LOCK,)).fetchone()[0]:
            print(json.dumps({"skipped": "another refresh is running"}))
            return 0
        try:
            sweep_leftovers(meta)
            for got in build(dsn, args.view):
                print(json.dumps(got))
        finally:
            meta.execute("SELECT pg_advisory_unlock(%s)", (REFRESH_LOCK,))
    return 0


def _heartbeat(dsn: str) -> Any:
    """The refresh's ``view_state.Heartbeat``: progress = ``view_state.RunProgress`` over the
    run's own sessions (they carry the unit's ``PGAPPNAME``) and its own processes; each beat
    stamps the current step's views. Its own connection (the run's connections are busy)."""
    import psycopg
    from operating.pg import view_state
    app = os.environ.get("PGAPPNAME") or "business_views"
    state: dict[str, Any] = {}

    def conn() -> Any:
        if state.get("c") is None or state["c"].closed:
            state["c"] = psycopg.connect(dsn, autocommit=True, connect_timeout=10,
                                         application_name=f"{app}-heartbeat")
        return state["c"]

    progress = view_state.RunProgress(lambda sql, params: conn().execute(sql, params)
                                      .fetchone(), app)

    def on_beat(views: Sequence[str], phase: str) -> None:
        if view_state.ready(conn(), SCHEMA):
            view_state.beat(conn(), SCHEMA, [v for v in views if v in VIEWS], phase)
    return view_state.Heartbeat(progress, on_beat)


def _stop_on_term() -> None:
    """SIGTERM (the unit's time limit, a stop) unwinds like an error: the view being built
    drops its ``_next`` tables and the views already swapped in stay (each its own
    commit); the next run starts with what is still missing."""
    import signal

    def stop(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)


if __name__ == "__main__":
    # run as the package module, so the supply views register in the one VIEWS
    from operating.pg import business_views as _package
    sys.exit(_package.main())

