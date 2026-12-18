"""What business records say about a source record: the rows of the curated business views
(``biz.*``, the views Ask reads: lots, batches, purchase orders and their lines, stock ...)
that a source record is read into, the rows of the records it names, and the rows that are
parts of those (a PO's lines, a batch's materials). One definition, read by the alert judge
(``operating.alert_judge``) so it reasons over what the records mean, never over a source's
own field codes.

A record reaches a business row three ways, each said beside the row:

* **its own**: a row of a business record view (``View.classed``) whose lineage holds the
  record (``biz.lineage.object_ids``);
* **named**: a row holding a record this one links to by a firm link (``SOLID_TIERS``; a lead
  never makes context: conservative identity), outgoing only (what the record itself names;
  a product named by a batch line, the batch it belongs to);
* **part of**: a row of a business view whose own ``*_handle`` column names one of the rows
  above, when that row does not stand for a master record (a row of a ``View.master`` view,
  or a row whose handle is a master row's: a product's stock; a customer, a supplier or a
  product is named by thousands of transactions, while a PO or a batch is named by its own
  lines, receipts, lots and materials).

Nothing is cut: every row reached is returned. A row is never returned when an AI reader may
not open it (``view_reads.READABLE``, ``ai_ok``), when it is a test record, or when its
lineage holds a record naming an excluded person; each of those is counted, never shown.

What a reader of a row needs (the caller requires it of anyone shown what was read from it):
its access class, and per column its column class's requirement (``biz.col_classes``, the
door's own per-column rule: Ask states a column only to a reader meeting it). A column with
no marking and no requirement is open. A column's requirement is expressed in the ids the
alerts' read door re-checks (``alerts.read``: ``needs`` access classes, ``col_needs`` column
classes), each standing for exactly one part of it under the door's own rules
(``assist_workflow_door``):

* its marking set (a price, a finance figure): a column class whose only requirement is that
  set (``col_classes`` with no ``needs`` and those markings);
* its ``need`` (the sources its value was derived from: audience keys, record and document
  markings): the access class stating exactly those (``access_classes``: a door allows one
  under the same three rules as a column's need).

The caller decides which of those columns to show (``Row.within``). A column whose
requirement no class stands for is withheld (counted, never shown).

**How rows like it read** (``peers``): what a value means is often how the rest of its view
reads (a batch not yet made is On-Hold like every other one). For a row with a declared
status (``business_views.STATUS_COLS``), the rows of its view in the same status and under
the same access and column class (so whoever may read the row may read every one of them)
are counted, with each shown column every one of them states alike. Data, never a rule: the
model reads it beside the row.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
import json
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

OWN, NAMED, PART = "own", "named", "part"

# columns that say how a row was built, never what it states
_PLUMBING = frozenset({"handle", "access_class", "col_class", "ai_ok", "record_class",
                       "value_copies_marked", "value_disputes_marked"})


def _bv() -> Any:
    from operating.pg import business_views as bv
    return bv


def business_views() -> dict[str, Any]:
    """The business record views (``View.classed``) by name: one row per business thing."""
    return {k: v for k, v in _bv().VIEWS.items() if v.classed}


def _handle_cols(view: Any) -> list[str]:
    return [c.name for c in view.cols if c.name.endswith("_handle")]


@dataclass
class Row:
    """One business view row as the judge is shown it."""
    view: str
    handle: str
    cols: dict[str, Any]
    access_class: int
    col_needs: frozenset[int]       # the column classes its shown columns need
    objects: tuple[str, ...]
    # its columns with a requirement: column -> (access classes, column classes) standing
    # for it (module docstring)
    marked: dict[str, tuple[frozenset[int], frozenset[int]]] = field(default_factory=dict)
    needs: frozenset[int] = frozenset()   # the access classes its shown columns need
    col_class_id: int = 0                 # its column class (the store's, for ``peers``)
    like: Optional["Peers"] = None        # how rows like it read (``peers``), when asked

    @property
    def key(self) -> tuple[str, str]:
        return (self.view, self.handle)

    @property
    def shown(self) -> tuple[str, str, frozenset[str]]:
        """The row as shown: which columns (two readings of a row may show different ones)."""
        return (self.view, self.handle, frozenset(self.cols))

    def within(self, may: Callable[[frozenset[int], frozenset[int]], bool]
               ) -> tuple["Row", int]:
        """The row with only the columns whose requirement ``may`` allows (access classes,
        column classes), and how many stated columns that leaves out."""
        cols, access, needs, out = {}, set(), set(), 0
        for k, v in self.cols.items():
            got = self.marked.get(k)
            if got is not None and not may(*got):
                out += v is not None
                continue
            cols[k] = v
            if got is not None and v is not None:
                access |= got[0]
                needs |= got[1]
        return Row(self.view, self.handle, cols, self.access_class, frozenset(needs),
                   self.objects, {k: m for k, m in self.marked.items() if k in cols},
                   frozenset(access), self.col_class_id), out


@dataclass
class Reach:
    """How a record reaches a row: ``own``, ``named`` (``via`` the link type) or ``part``
    (the row names ``head``, a row the record reached, by its column ``via``)."""
    row: tuple[str, str]
    how: str
    via: str = ""
    head: Optional[tuple[str, str]] = None


@dataclass
class Context:
    rows: dict[tuple[str, str], Row] = field(default_factory=dict)
    reach: dict[str, list[Reach]] = field(default_factory=dict)   # object id -> rows reached
    missing: list[str] = field(default_factory=list)   # business views not in the store
    # rows standing for a master record (a customer, a supplier, a product, its stock): many
    # unrelated things reach the same one, so sharing one makes two things no closer
    master: set[tuple[str, str]] = field(default_factory=set)
    not_for_ai: int = 0               # rows an AI reader may not open (not shown)
    withheld: int = 0                 # columns withheld for their requirement (not shown)
    narrower: int = 0                 # rows left out: fewer may read them (the caller's count)
    peers: dict[tuple, Optional["Peers"]] = field(default_factory=dict)   # ``peers`` memo
    excluded: int = 0                 # rows holding a record naming an excluded person
    test: int = 0                     # test records (not business)

    def of(self, object_ids: Iterable[str]) -> list[Reach]:
        """The rows the records reach, each once (the first way it is reached)."""
        out: dict[tuple[str, str], Reach] = {}
        for oid in object_ids:
            for r in self.reach.get(oid, ()):
                if r.row in self.rows:
                    out.setdefault(r.row, r)
        return list(out.values())


_OWN_SQL = """
SELECT l.view, l.handle, l.object_ids,
       EXISTS (SELECT 1 FROM ontology.people_excluded_objects p
               WHERE p.object_id = ANY(l.object_ids)) AS excluded
FROM {s}.lineage l
WHERE l.object_ids && %(oids)s::text[] AND l.view = ANY(%(views)s)
"""

_NAMED_SQL = """
SELECT from_id, link_type, to_id FROM {s}.record_links
WHERE from_id = ANY(%(oids)s) AND tier = ANY(%(tiers)s) AND to_id <> from_id
"""

_LINEAGE_SQL = """
SELECT l.view, l.handle, l.object_ids,
       EXISTS (SELECT 1 FROM ontology.people_excluded_objects p
               WHERE p.object_id = ANY(l.object_ids)) AS excluded
FROM {s}.lineage l WHERE l.view = %(view)s AND l.handle = ANY(%(handles)s)
"""


def _row_sql(schema: str, view: str) -> str:
    from operating import measures
    from operating.pg import view_reads
    return (f"SELECT to_jsonb(b), {view_reads.READABLE} AND b.ai_ok IS TRUE, "
            f"{measures.test_record_sql('b')}, c.marks, c.needs FROM {schema}.{view} b "
            f"JOIN {schema}.access_classes a ON a.id = b.access_class "
            f"JOIN {schema}.col_classes c ON c.id = b.col_class "
            "WHERE b.handle = ANY(%(handles)s)")


def _json(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return raw


def marking_set(raw: Any) -> Optional[frozenset[str]]:
    """A column's marking set (``col_classes.marks`` value: a JSON array of markings, as the
    door reads it); None when it is not one (the column is then withheld)."""
    got = _json(raw)
    if not isinstance(got, list) or not all(isinstance(x, str) for x in got):
        return None
    return frozenset(got)


def _strs(raw: Any) -> Optional[tuple[str, ...]]:
    got = _json(raw)
    if not isinstance(got, (list, tuple)) or not all(isinstance(x, str) for x in got):
        return None
    return tuple(sorted(set(got)))


Need = tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]   # audience keys, rec, doc marks


def need_of(raw: Any) -> Optional[Need]:
    """A column's need as the door reads it (``_need_held``: not blocked; audience keys,
    record marking sets, document markings); None when it is not one."""
    got = _json(raw)
    if not isinstance(got, Mapping) or got.get("blocked", True) is not False:
        return None
    parts = tuple(_strs(got.get(k)) for k in ("audience_keys", "rec_marks", "doc_marks"))
    return None if any(p is None for p in parts) else parts   # type: ignore[return-value]


@dataclass
class Classes:
    """The ids standing for one part of a requirement each (module docstring)."""
    by_marks: dict[frozenset[str], int]     # marking set -> column class
    by_need: dict[Need, int]                # need -> access class

    def of(self, marks: Any, need: Any) -> Optional[tuple[frozenset[int], frozenset[int]]]:
        """(access classes, column classes) for a column's marks and need (either None:
        none); None when no class stands for a part."""
        access, cols = set(), set()
        if marks is not None:
            m = marking_set(marks)
            cid = self.by_marks.get(m) if m else None
            if m is None or (m and cid is None):
                return None
            if cid is not None:
                cols.add(cid)
        if need is not None:
            n = need_of(need)
            if n is None:
                return None
            if n[0] or n[2] or any(x not in ("", "[]") for x in n[1]):   # requires something
                aid = self.by_need.get(n)
                if aid is None:
                    return None
                access.add(aid)
        return frozenset(access), frozenset(cols)


def classes(conn: Any, schema: str) -> Classes:
    """``Classes`` from ``col_classes`` (those with no needs, by the union of their marks'
    sets) and ``access_classes`` (not blocked, by their three requirements)."""
    by_marks: dict[frozenset[str], int] = {}
    for cid, marks in conn.execute(
            f"SELECT id, marks FROM {schema}.col_classes WHERE needs = '{{}}'::jsonb "
            "ORDER BY id").fetchall():
        got = _json(marks)
        sets = [marking_set(v) for v in got.values()] if isinstance(got, Mapping) else [None]
        if sets and not any(x is None for x in sets):
            by_marks.setdefault(frozenset().union(*sets), int(cid))   # type: ignore[arg-type]
    by_need: dict[Need, int] = {}
    for aid, aks, rms, dms in conn.execute(
            f"SELECT id, audience_keys, rec_marks, doc_marks FROM {schema}.access_classes "
            "WHERE blocked IS FALSE ORDER BY id").fetchall():
        parts = (_strs(aks), _strs(rms), _strs(dms))
        if not any(p is None for p in parts):
            by_need.setdefault(parts, int(aid))                       # type: ignore[arg-type]
    return Classes(by_marks, by_need)


def read(conn: Any, object_ids: Sequence[str], *, schema: Optional[str] = None) -> Context:
    """The business rows the records ``object_ids`` reach (module docstring), with how."""
    s = schema or _bv().SCHEMA
    ctx = Context()
    oids = sorted({o for o in object_ids if o})
    if not oids:
        return ctx
    views = {}
    for name, view in business_views().items():
        if conn.execute("SELECT to_regclass(%s)", (f"{s}.{name}",)).fetchone()[0] is None:
            ctx.missing.append(name)
        else:
            views[name] = view
    found: dict[tuple[str, str], tuple[str, ...]] = {}
    barred: set[tuple[str, str]] = set()

    def lineage(rows: Iterable[Sequence[Any]]) -> list[tuple[str, str]]:
        got = []
        for view, handle, objs, excluded in rows:
            key = (view, handle)
            if excluded:
                if key not in barred:
                    barred.add(key)
                    ctx.excluded += 1
                continue
            found[key] = tuple(objs or ())
            got.append(key)
        return got

    # its own rows
    for key in lineage(conn.execute(_OWN_SQL.replace("{s}", s),
                                    {"oids": oids, "views": sorted(views)}).fetchall()):
        for oid in found[key]:
            if oid in oids:
                ctx.reach.setdefault(oid, []).append(Reach(key, OWN))
    # the rows of the records each names (firm links, outgoing)
    named: dict[str, list[tuple[str, str]]] = {}
    for frm, ltype, to in conn.execute(_NAMED_SQL.replace("{s}", s), {
            "oids": oids, "tiers": list(_bv().SOLID_TIERS)}).fetchall():
        named.setdefault(to, []).append((frm, ltype))
    if named:
        for key in lineage(conn.execute(_OWN_SQL.replace("{s}", s), {
                "oids": sorted(named), "views": sorted(views)}).fetchall()):
            for to in found[key]:
                for frm, ltype in named.get(to, ()):
                    ctx.reach.setdefault(frm, []).append(Reach(key, NAMED, ltype))
    # the rows that are parts of a non-master row reached (by their own *_handle columns)
    heads: dict[str, list[tuple[str, str]]] = {}
    for key in list(found):
        heads.setdefault(key[1], []).append(key)
    masters = sorted(k for k, v in views.items() if v.master)
    if heads and masters:
        for (handle,) in conn.execute(
                f"SELECT handle FROM {s}.lineage WHERE view = ANY(%(m)s) AND "
                "handle = ANY(%(h)s)", {"m": masters, "h": sorted(heads)}).fetchall():
            ctx.master.update(heads.pop(handle, ()))
    parts: dict[tuple[str, str], list[tuple[tuple[str, str], str]]] = {}
    if heads:
        for name, view in sorted(views.items()):
            for col in _handle_cols(view):
                for handle, ref in conn.execute(
                        f"SELECT handle, {col} FROM {s}.{name} WHERE {col} = ANY(%(h)s)",
                        {"h": sorted(heads)}).fetchall():
                    for head in heads.get(ref, ()):
                        if (name, handle) != head:
                            parts.setdefault((name, handle), []).append((head, col))
        by_view: dict[str, list[str]] = {}
        for view, handle in parts:
            if (view, handle) not in found:
                by_view.setdefault(view, []).append(handle)
        for view, handles in sorted(by_view.items()):
            lineage(conn.execute(_LINEAGE_SQL.replace("{s}", s),
                                 {"view": view, "handles": sorted(handles)}).fetchall())
        for oid, reached in list(ctx.reach.items()):
            mine = {r.row for r in reached}
            for part, via in parts.items():
                if part in found:
                    for head, col in via:
                        if head in mine:
                            reached.append(Reach(part, PART, col, head))
                            break
    # the rows themselves, each column as its column class allows (module docstring)
    per_view: dict[str, list[str]] = {}
    for view, handle in found:
        per_view.setdefault(view, []).append(handle)
    ids: Optional[Classes] = None
    for view, handles in sorted(per_view.items()):
        for got, readable, test, marks, needs in conn.execute(
                _row_sql(s, view), {"handles": sorted(handles)}).fetchall():
            data = got if isinstance(got, Mapping) else json.loads(got)
            key = (view, str(data.get("handle")))
            if test:
                ctx.test += 1
                continue
            if not readable:
                ctx.not_for_ai += 1
                continue
            marks, needs = _json(marks), _json(needs)
            if not isinstance(marks, Mapping) or not isinstance(needs, Mapping):
                ctx.not_for_ai += 1          # a column rule that cannot be read: not shown
                continue
            cols: dict[str, Any] = {}
            marked: dict[str, tuple[frozenset[int], frozenset[int]]] = {}
            order = {c.name: i for i, c in enumerate(views[view].cols)}   # the view's own
            for k, v in sorted(data.items(), key=lambda kv: (order.get(kv[0], len(order)),
                                                              kv[0])):
                if k in _PLUMBING:
                    continue
                if k in marks or k in needs:
                    if ids is None:
                        ids = classes(conn, s)
                    got = ids.of(marks.get(k), needs.get(k))
                    if got is None:
                        ctx.withheld += v is not None
                        continue
                    marked[k] = got
                cols[k] = v
            row = Row(view, key[1], cols, int(data.get("access_class") or 0), frozenset(),
                      found.get(key, ()), marked, col_class_id=int(data.get("col_class") or 0))
            ctx.rows[key] = row.within(lambda _a, _c: True)[0]
    return ctx


def _plain(v: Any) -> str:
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)
    if isinstance(v, (Decimal, float)):
        return format(Decimal(str(v)).normalize(), "f")
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return str(v)


def _disputes(raw: Mapping[str, Any]) -> str:
    """``value_disputes`` as what each system states (its system, value, unit, currency per
    copy), without the copies' own handles and capture times."""
    out = []
    for prop, copies in sorted(raw.items()):
        said = [" ".join(_plain(c[k]) for k in ("system", "value", "unit", "currency")
                         if isinstance(c, Mapping) and c.get(k) not in (None, ""))
                for c in (copies if isinstance(copies, list) else [copies])]
        out.append(f"{prop}: " + " / ".join(x for x in said if x))
    return "{" + "; ".join(out) + "}"


@dataclass(frozen=True)
class Peers:
    """The rows like a row (its view, status, access and column class): how many, and the
    columns every one of them states alike, with that value."""
    status: str
    value: str
    count: int
    alike: tuple[tuple[str, Any], ...]

    def text(self) -> str:
        said = "; ".join(f"{k}={_plain(v)}" for k, v in self.alike)
        return (f"every one of the {self.count} rows of its view with {self.status}="
                f"{_plain(self.value)} states " + (said or "nothing else alike"))


def status_of(view: str) -> Optional[str]:
    """The view's declared status column (``STATUS_COLS``, the first it has), if any."""
    v = _bv().VIEWS.get(view)
    return next((c for c in _bv().STATUS_COLS if v is not None and v.col(c)), None)


def peers(conn: Any, row: Row, memo: dict[tuple, Optional[Peers]],
          schema: Optional[str] = None) -> Optional[Peers]:
    """``Peers`` of ``row`` (module docstring), over the columns it shows that state a plain
    value (text, number, flag); None when its view declares no status or it states none, or
    it is alone. ``memo``: by (view, status value, classes, columns)."""
    col = status_of(row.view)
    value = row.cols.get(col) if col else None
    if col is None or value is None or isinstance(value, (dict, list)):
        return None
    cols = sorted(k for k, v in row.cols.items() if k != col and not _is_handle(k)
                  and v is not None and not isinstance(v, (dict, list)))
    key = (row.view, value, row.access_class, row.col_class_id, tuple(cols))
    if key not in memo:
        from operating.pg import view_reads
        s = schema or _bv().SCHEMA
        for name in (row.view, col, *cols):
            view_reads._ident(name, "column")
        agg = ", ".join(f"count(DISTINCT {c}::text), count({c})" for c in cols)
        got = conn.execute(
            f"SELECT count(*){', ' + agg if agg else ''} FROM {s}.{row.view} b WHERE {col} = "
            "%(v)s AND access_class = %(a)s AND col_class = %(c)s AND NOT "
            f"{_test_sql()}",
            {"v": value, "a": row.access_class, "c": row.col_class_id}).fetchone()
        n = int(got[0])
        alike = tuple((c, row.cols[c]) for i, c in enumerate(cols)
                      if got[1 + 2 * i] == 1 and got[2 + 2 * i] == n)
        memo[key] = Peers(col, value, n, alike) if n > 1 else None
    return memo[key]


def _test_sql() -> str:
    from operating import measures
    return measures.test_record_sql("b")


def _is_handle(col: str) -> bool:
    return col.endswith("_handle") or col.endswith("_handles")


def row_text(row: Row, ids: Optional[Mapping[str, str]] = None) -> str:
    """``_row_text`` and, when known, how rows like it read (``peers``)."""
    text = _row_text(row, ids)
    return text + (f" ({row.like.text()})" if row.like is not None else "")


def _row_text(row: Row, ids: Optional[Mapping[str, str]] = None) -> str:
    """A row as the model reads it: its view and every column that states something. A
    column naming another row by its handle (``*_handle``) is shown as that row's id in
    ``ids`` when it is shown too, else left out (a handle states nothing to a reader);
    ``value_copies`` (every copy's statement where copies agree) is left out, the copies'
    disagreements (``value_disputes``) are kept; ``pilot`` only when set."""
    ids = ids or {}
    cells = []
    for k, v in row.cols.items():
        if v is None or v == "" or v == [] or v == {} or k == "value_copies" \
                or k == "is_test" or (k == "pilot" and v is not True):
            continue
        if _is_handle(k):
            named = [ids[h] for h in (v if isinstance(v, list) else [v]) if h in ids]
            if not named:
                continue
            v = ", ".join(named)
        elif k == "value_disputes" and isinstance(v, Mapping):
            v = _disputes(v)
        cells.append(f"{k}={_plain(v)}")
    return f"{row.view}: {'; '.join(cells)}"
