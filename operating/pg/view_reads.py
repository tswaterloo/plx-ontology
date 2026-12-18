"""The one thin trusted-view reader shared by the object-id readers (``stock_reads``,
``po_line_reads``, ``receivable_reads``, ``cash_reads``).

Every stated-figure reader over ``biz.*`` applies the exact same contract guards:
* AI-readable row (``ai_ok``, not ``blocked``, no document marks, no non-empty record marks);
* column-level marking/needs check on every read figure (``open_col`` / ``readable``);
* real business records only (``NOT measures.test_record_sql``);
* cross-view twin deduplication driven from the registry (``business_views_twins``), never
  hand-coded per reader;
* disagreement suppression across rows for one object id (never guess between conflicting
  figures).
"""
from __future__ import annotations

from decimal import Decimal
import json
import re
from typing import Any, Mapping, Sequence

from operating import measures
from operating.pg import business_views_twins as twins

_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")

# The one fail-closed "an AI reader may open this row" clause (also imported by
# autopilot_changes via stock_reads): not blocked, no document marks, no non-empty record
# marks (no ``ai_ok``: the owner dropped the Freightcom no-AI rule on 11-23); the access class
# is ``a`` (callers still pass ``r``, the row's alias, which the clause no longer reads).
READABLE = """NOT a.blocked AND coalesce(array_length(a.doc_marks, 1), 0) = 0
          AND NOT EXISTS (SELECT 1 FROM unnest(a.rec_marks) m WHERE m NOT IN ('[]', ''))"""
# plus a column nobody marks: no column marking or further requirement on the figure
_READABLE = READABLE + " AND (c.marks -> '{q}') IS NULL AND (c.needs -> '{q}') IS NULL"
# a column whose own marking or requirement the reader of the row may not meet is not stated
_OPEN = "CASE WHEN (c.marks -> '{q}') IS NULL AND (c.needs -> '{q}') IS NULL THEN {e} END"


def _ident(name: str, label: str) -> str:
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"invalid {label}: {name!r}")
    return name


def readable(alias: str, column: str) -> str:
    """The row clause plus ``column`` carrying no marking or further requirement (the access
    class is ``a``, the column class ``c``)."""
    return _READABLE.format(r=_ident(alias, "alias"), q=_ident(column, "column"))


def open_col(column: str, expr: str | None = None) -> str:
    """SQL expression returning ``expr`` (default ``b.<column>``) only when ``column`` carries
    no column marking or requirement, else NULL."""
    col = _ident(column, "column")
    return _OPEN.format(q=col, e=expr or f"b.{col}")


def from_view(view: str, required_col: str, *, ids_alias: str = "l", join: str = "",
              by_oids: bool = True, unnest_oids: bool | None = None, extra: str = "") -> str:
    """Canonical ``FROM biz.<view> b ... WHERE ...`` joining lineage, access_classes and
    col_classes, excluding test rows and enforcing ``readable('b', required_col)``.
    When ``by_oids`` is True, unnests ``{ids_alias}.object_ids`` and filters by a JSON array
    parameter ``?`` (for ``u.oid``). Set ``unnest_oids=True`` with ``by_oids=False`` to unnest
    every row's object ids without filtering."""
    v = _ident(view, "view")
    req = _ident(required_col, "required_col")
    alias = _ident(ids_alias, "ids_alias")
    if by_oids and unnest_oids is False:
        raise ValueError("by_oids=True requires unnest_oids=True (or None)")
    do_unnest = by_oids if unnest_oids is None else unnest_oids
    join_part = f"{join.strip()} " if join.strip() else ""
    extra_part = f" {extra.strip()}" if extra.strip() else ""
    unnest = f"CROSS JOIN LATERAL unnest({alias}.object_ids) AS u(oid) " if do_unnest else ""
    where = "u.oid IN (SELECT value FROM json_each(?)) AND " if by_oids else ""
    return (
        f"FROM biz.{v} b JOIN biz.lineage l ON l.view = '{v}' AND l.handle = b.handle "
        f"{join_part}JOIN biz.access_classes a ON a.id = b.access_class "
        f"JOIN biz.col_classes c ON c.id = b.col_class "
        f"{unnest}WHERE {where}NOT {measures.test_record_sql('b')} "
        f"AND {readable('b', req)}{extra_part}"
    )


def money_text(value: Any) -> str | None:
    """Normalized decimal text (no trailing zeros or scientific notation), or None."""
    return None if value is None else format(Decimal(str(value)).normalize(), "f")


def cites_map(raw: Any) -> Mapping[str, Any]:
    """Decode ``lineage.cites`` (JSON text or already-decoded Mapping) safely."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, Mapping) else {}


def differing(group: Sequence[Mapping[str, Any]], keys: Sequence[str], *,
              ignore_none: bool = False) -> list[str]:
    """The columns in ``keys`` the rows of ``group`` state differently (``ignore_none``: a
    row stating nothing for one is not counted)."""
    if ignore_none:
        return [k for k in keys if len({r[k] for r in group if r[k] is not None}) > 1]
    return [k for k in keys if len({r[k] for r in group}) > 1]


def with_copies(head: dict[str, Any], group: Sequence[Mapping[str, Any]],
                differ: Sequence[str], shown: Sequence[str],
                handles: Mapping[str, str] | None = None) -> dict[str, Any]:
    """``head`` (one record's figures read from several rows) with every row's figures:
    when the rows state a figure differently, none of them is chosen over another: the
    head states it as None (never 0, never one row's), ``handles`` (figure -> the head's key
    holding its cite) loses its cite, and ``copies`` lists each row's ``shown`` keys, so a
    reader sees every statement. Rows that agree: ``head`` as it is, without ``copies``."""
    if not differ:
        return head
    for key in differ:
        head[key] = None
        cite = (handles or {}).get(key)
        if cite is not None:
            if isinstance(head.get("handles"), dict):
                head["handles"][cite] = None
            else:
                head[cite] = None
    head["copies"] = [{k: r.get(k) for k in shown} for r in group]
    return head


def stands_for_keys(conn: Any, secondary: str, primary: str,
                    schema: str = "biz") -> dict[str, set[str]]:
    """Every ``('oid', object_id)`` and ``('handle', target_handle)`` of ``primary`` that
    ``secondary`` stands for, read from the C2 twin declaration (``business_views_twins``)."""
    out: dict[str, set[str]] = {"oid": set(), "handle": set()}
    for kind, key in conn.execute(twins.stands_for_sql(secondary, primary, schema)):
        out[kind].add(key)
    return out
