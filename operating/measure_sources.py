"""A catalogue measure whose rows are one curated business view's, with columns of the views
its rows join by handle (ASK-GENIE 17.4 G2, master plan G2; contract census C9: a measure reads
the curated views and never the generic ``records``).

A measure entry names ``source``: ``{"view": <business view>, "columns": {<name>: <how>}}``.
The measure's statement is then made over one derived table built here from that view (so the
reader's door decides every row, as for any statement). The columns are the entry's own
definition, stated in the catalogue:

* ``{"column": c}``: the view's own column ``c``, as the view states it (its type, its NULL);
  with ``"only": {"column": b, "is": v}`` the value is kept only on rows whose own column
  ``b`` states ``v`` (else NULL): a column the view fills from more than one basis (a stated
  date beside an estimated one) is read on the basis the definition means, so an estimate is
  never counted as what the measure states, and the column's fill stays its true fill;
* ``{"via": h, "to": <business view>, "column": c, "as": <fn>}``: column ``c`` of the row of
  view ``to`` whose ``handle`` is this row's ``h`` (a handle column of the view), ``fn`` of it
  (min, max or bool_or) when more than one row answers.

``derived``: columns computed from the others (plain SQL over the names above). Fill of every
column is measured on the data (``operating/source_health.py``) and a measure's ``requires``
lines read it: a thin column reads "not measurable" with its fill, never a number.

A source names a view the business views declare and columns those views have, or it is
refused when the catalogue loads: a raw record type is no source (the generic ``records`` is
no relation a model-facing or saved read may name, ``operating.pg.sql_views.RAW``).
"""
from __future__ import annotations

import re
from typing import Any, Mapping

_NAME = re.compile(r"^[a-z][a-z_0-9]{0,40}$")
_VIEW = re.compile(r"^[a-z][a-z_0-9]{0,60}$")
AGGREGATES = ("min", "max", "bool_or")


class SourceError(ValueError):
    """A source definition that cannot be made into a statement: refused when the catalogue
    loads, never guessed."""


def _columns(view: str) -> frozenset[str] | None:
    """The declared columns of business view ``view`` (with ``handle``), None when no
    business view has that name."""
    from operating.pg import business_views as bv
    v = bv.VIEWS.get(view)
    return None if v is None else frozenset(c.name for c in v.cols) | {"handle"}


def columns_of(m: Mapping[str, Any]) -> list[str]:
    src = m["source"]
    return [*src["columns"], *(src.get("derived") or {})]


def views_of(m: Mapping[str, Any]) -> list[str]:
    """The business views measure ``m``'s source reads: its own view, then each joined one."""
    src = m["source"]
    out = [src["view"]]
    for how in src["columns"].values():
        if "via" in how and how["to"] not in out:
            out.append(how["to"])
    return out


def check(m: Mapping[str, Any]) -> None:
    """Refuse (``SourceError``) a source that is not a plain one over declared views."""
    mid, src = m.get("id"), m.get("source")
    if not isinstance(src, Mapping) or "type" in src:
        raise SourceError(f"measure {mid}: a source reads a business view, never a record "
                          "type (the generic records are no measure's source)")
    view = str(src.get("view", ""))
    own = _columns(view) if _VIEW.match(view) else None
    if own is None:
        raise SourceError(f"measure {mid}: source view {view!r} is no business view")
    cols = src.get("columns")
    if not isinstance(cols, Mapping) or not cols:
        raise SourceError(f"measure {mid}: source has no columns")
    for name, how in cols.items():
        if not _NAME.match(name) or not isinstance(how, Mapping):
            raise SourceError(f"measure {mid}: column {name!r} is not plain")
        if set(how) - {"column", "via", "to", "as", "only"}:
            raise SourceError(f"measure {mid}: column {name!r} says more than a column")
        only = how.get("only")
        if only is not None and ("via" in how or not isinstance(only, Mapping)
                                 or set(only) != {"column", "is"}
                                 or str(only["column"]) not in own
                                 or not isinstance(only["is"], str)
                                 or not _NAME.match(only["is"])):
            raise SourceError(f"measure {mid}: column {name!r} is kept only where a column "
                              "of its own view states a plain value")
        col = str(how.get("column", ""))
        if "via" in how:
            to = str(how.get("to", ""))
            theirs = _columns(to) if _VIEW.match(to) else None
            if theirs is None or str(how["via"]) not in own or col not in theirs \
                    or how.get("as") not in AGGREGATES:
                raise SourceError(f"measure {mid}: joined column {name!r} is not a column of "
                                  "a business view reached by one of the view's handles")
        elif col not in own or "to" in how or "as" in how:
            raise SourceError(f"measure {mid}: column {name!r} is no column of {view}")
    for name, expr in (src.get("derived") or {}).items():
        if not _NAME.match(name) or name in cols or not isinstance(expr, str) \
                or ";" in expr or "--" in expr:
            raise SourceError(f"measure {mid}: derived column {name!r} is not plain")
    known = set(columns_of(m))
    for field in ("per", "date"):
        if m.get(field) and m[field] not in known:
            raise SourceError(f"measure {mid}: {field} {m[field]!r} is not a source column")
    if m.get("date"):
        how = cols.get(m["date"])
        from operating.pg import business_views as bv
        target = bv.VIEWS[how["to"]] if how and "via" in how else bv.VIEWS[view]
        kinds = {c.name: c.kind for c in target.cols}
        if how is None or kinds.get(how["column"]) not in ("date", "timestamp", "timestamptz"):
            raise SourceError(f"measure {mid}: date {m['date']!r} is not a date column")
    for d in m.get("dimensions") or ():
        if d not in known:
            raise SourceError(f"measure {mid}: dimension {d!r} is not a source column")


def from_sql(m: Mapping[str, Any], schema: str = "") -> str:
    """The derived table of measure ``m``: one row per row of its view, ``handle`` and each
    column; ``schema`` qualifies the views read (none: the reader's own, the door's)."""
    src = m["source"]
    q = f"{schema}." if schema else ""
    cells, joins = ["r.handle"], []
    for name, how in src["columns"].items():
        if "via" in how:
            joins.append(f" LEFT JOIN LATERAL (SELECT {how['as']}(t.{how['column']}) AS {name} "
                         f"FROM {q}{how['to']} t WHERE t.handle = r.{how['via']}) j_{name} ON true")
            cells.append(f"j_{name}.{name}")
        elif "only" in how:
            cells.append(f"CASE WHEN r.{how['only']['column']} = '{how['only']['is']}' "
                         f"THEN r.{how['column']} END AS {name}")
        else:
            cells.append(f"r.{how['column']} AS {name}")
    base = f"SELECT {', '.join(cells)} FROM {q}{src['view']} r" + "".join(joins)
    derived = src.get("derived") or {}
    alias = f"src_{m['id']}"
    if not derived:
        return f"({base}) AS {alias}"
    return (f"(SELECT b.*, " + ", ".join(f"({e}) AS {n}" for n, e in derived.items())
            + f" FROM ({base}) b) AS {alias}")


def is_derived(view: str) -> bool:
    """Whether a statement's FROM is a derived source table (its date columns are days)."""
    return view.startswith("(")
