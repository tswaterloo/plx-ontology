"""Contract C2, cross-view twin relations: which curated business views represent the same
business document or entity as another view, declared once in the view registry so every
reader, Ask query and build-your-own SQL gets the rule by construction rather than re-coding
deduplication per reader.

For example, Sage AR invoices and credit notes appear both as ``sales_invoices`` rows (the
one revenue/invoice view, Sage + BC) and as ``receivable_documents`` rows (Sage's full AR
ledger, including receipts, prepayments and paid dates, linked by ``invoice_handle``).
Likewise ``customer_balances`` is the open subset of ``receivable_documents`` (same handle),
``supplier_balances`` is the open subset of ``supplier_invoices`` (same handle), ``stock`` is
the inventory view of ``products`` (same handle), and ``finished_products`` is FileMaker's
finished-product catalog view of ``products`` (linked by ``product_handle``).

* ``STANDS_FOR`` declares every such relation once (``StandsFor``).
* ``describe_view`` exposes ``stands_for`` and ``stood_for_by`` in ``business_views.dictionary``
  and ``plx.sql`` ``describe`` (via ``ontology_tools_sql_catalog._dictionary``).
* ``overlap_between`` flags any SQL query reading both sides of a direct or transitive twin
  relation so Ask and custom queries never double-count them.
* ``stands_for_sql`` and ``unlinked_primary_clause`` generate deduplication SQL from the
  declaration (``stands_for_sql`` is used by ``view_reads.stands_for_keys`` / ``cash_reads``;
  ``receivable_reads`` reads ``between(...)`` for the join column).
* ``gaps`` is enforced by ``operating/tests/test_view_twins.py``.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping

MIN_WHY = 40   # plain rule + evidence, never a stub
AUTHORITATIVE = frozenset({"primary", "secondary"})
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


@dataclass(frozen=True)
class StandsFor:
    """Cross-view twin relation (contract C2): rows of ``secondary`` whose ``link`` column is
    non-null represent the same business thing as one row of ``primary`` (``link == 'handle'``
    when both views share the same row handle; else a handle column on ``secondary`` such as
    ``invoice_handle``). ``authoritative`` names which view wins when both are combined into
    one book (``'secondary'`` or ``'primary'``)."""
    secondary: str
    primary: str
    link: str
    why: str
    authoritative: str = "secondary"


# Every cross-view twin relation among the curated business views, declared once.
STANDS_FOR: tuple[StandsFor, ...] = (
    StandsFor(
        "receivable_documents", "sales_invoices", "invoice_handle",
        "Every Sage AR invoice and credit note row in receivable_documents (invoice_handle IS "
        "NOT NULL) is the same business document as that sales_invoices row; only receipts, "
        "prepayments, debit notes and unapplied cash (invoice_handle IS NULL) exist solely in "
        "receivable_documents. Never sum receivable_documents and sales_invoices together "
        "without excluding linked sales_invoices rows (or joining on "
        "receivable_documents.invoice_handle = sales_invoices.handle).",
        authoritative="secondary",
    ),
    StandsFor(
        "customer_balances", "receivable_documents", "handle",
        "Every row of customer_balances is an open receivable_documents row (status = 'open') "
        "with its as-of aging, sharing the same handle. Never sum customer_balances beside "
        "receivable_documents or sales_invoices.",
        authoritative="secondary",
    ),
    StandsFor(
        "supplier_balances", "supplier_invoices", "handle",
        "Every row of supplier_balances is an open supplier_invoices row (NOT paid) with its "
        "as-of aging, sharing the same handle. Never sum supplier_balances beside "
        "supplier_invoices.",
        authoritative="secondary",
    ),
    StandsFor(
        "stock", "products", "handle",
        "Every row of stock is the on-hand inventory view of the same products row (same "
        "handle). Join on handle; never count or union stock rows beside products rows.",
        authoritative="primary",
    ),
    StandsFor(
        "finished_products", "products", "product_handle",
        "Every finished_products row with a non-null product_handle is FileMaker's finished-"
        "product catalog view of that products row. Join on product_handle = products.handle; "
        "never count or union finished_products rows beside products rows.",
        authoritative="primary",
    ),
)


def _ident(name: str, label: str) -> str:
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"invalid {label}: {name!r}")
    return name


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _rel(schema: str, table: str) -> str:
    tbl = _q(_ident(table, "relation"))
    if not schema:
        return tbl
    return f"{_q(_ident(schema, 'schema'))}.{tbl}"


def of_view(view: str) -> list[StandsFor]:
    """``StandsFor`` declarations where ``view`` is the secondary view."""
    return [s for s in STANDS_FOR if s.secondary == view]


def for_view(view: str) -> list[StandsFor]:
    """``StandsFor`` declarations where ``view`` is the primary view."""
    return [s for s in STANDS_FOR if s.primary == view]


def between(secondary: str, primary: str) -> StandsFor | None:
    """The direct ``StandsFor`` declaration from ``secondary`` to ``primary``, or None."""
    return next((s for s in STANDS_FOR if s.secondary == secondary and s.primary == primary),
                None)


def _ancestors(view: str) -> dict[str, list[StandsFor]]:
    """Reachable primary views from ``view`` -> shortest chain of ``StandsFor`` edges."""
    found: dict[str, list[StandsFor]] = {}
    frontier: list[tuple[str, list[StandsFor]]] = [(view, [])]
    while frontier:
        cur, path = frontier.pop(0)
        for edge in of_view(cur):
            if edge.primary != view and edge.primary not in found:
                step = [*path, edge]
                found[edge.primary] = step
                frontier.append((edge.primary, step))
    return found


def overlap_between(views: Iterable[str]) -> list[dict[str, Any]]:
    """Cross-view twin warnings when a query reads both sides of any direct or transitive
    ``STANDS_FOR`` relation: each item names ``secondary``, ``primary``, ``on`` (join path),
    ``authoritative`` (when unambiguous across hops) and ``why``."""
    present = set(views)
    if len(present) < 2:
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for sec in sorted(present):
        for pri, chain in sorted(_ancestors(sec).items()):
            if pri not in present or (sec, pri) in seen:
                continue
            seen.add((sec, pri))
            if len(chain) == 1:
                edge = chain[0]
                out.append({"secondary": sec, "primary": pri, "on": edge.link,
                            "authoritative": edge.authoritative, "why": edge.why})
            else:
                hops = " -> ".join(f"{e.secondary}.{e.link}={e.primary}.handle" for e in chain)
                entry: dict[str, Any] = {
                    "secondary": sec, "primary": pri, "on": hops,
                    "why": f"{sec} is a subset/view of {pri} via {hops}: never sum or "
                           "count rows from both views together without deduplicating.",
                }
                sides = {e.authoritative for e in chain}
                if len(sides) == 1:
                    entry["authoritative"] = next(iter(sides))
                out.append(entry)
    return out


def describe_view(view: str) -> dict[str, Any]:
    """Dictionary metadata for ``view``: ``stands_for`` and/or ``stood_for_by`` (omitted when
    empty so unrelated views stay clean)."""
    out: dict[str, Any] = {}
    mine = of_view(view)
    if mine:
        out["stands_for"] = [{"view": s.primary, "on": s.link,
                              "authoritative": s.authoritative, "why": s.why} for s in mine]
    rev = for_view(view)
    if rev:
        out["stood_for_by"] = [{"view": s.secondary, "on": s.link,
                                "authoritative": s.authoritative, "why": s.why} for s in rev]
    return out


def stands_for_sql(secondary: str, primary: str, schema: str = "biz") -> str:
    """Canonical SQL yielding ``('oid', object_id)`` and ``('handle', target_handle)`` for
    every row of ``primary`` that ``secondary`` stands for, whoever may read ``secondary``
    (run against unscoped ``biz`` so a withheld secondary row still prevents silent fallback
    to a second copy). Pass ``schema=""`` for unqualified relation names."""
    rel = between(secondary, primary)
    if rel is None:
        raise ValueError(f"no declared StandsFor relation: {secondary!r} -> {primary!r}")
    col = _q(_ident(rel.link, "link column"))
    lineage = _rel(schema, "lineage")
    sec_tbl = _rel(schema, rel.secondary)
    return (
        f"SELECT 'oid', u.oid FROM {lineage} l "
        f"CROSS JOIN LATERAL unnest(l.object_ids) AS u(oid) "
        f"WHERE l.view = '{rel.secondary}' "
        f"UNION ALL "
        f"SELECT 'handle', {col} FROM {sec_tbl} "
        f"WHERE {col} IS NOT NULL"
    )


def unlinked_primary_clause(secondary: str, primary: str, primary_alias: str = "p",
                            schema: str = "biz") -> str:
    """SQL predicate keeping only rows of ``primary`` (alias ``primary_alias``) that no row of
    ``secondary`` stands for (contract C2 deduplication). Non-fallback on withheld secondary
    rows holds when evaluated against unscoped ``biz``; against a row-filtered door schema
    (``schema=""``), it deduplicates among rows visible to that reader."""
    rel = between(secondary, primary)
    if rel is None:
        raise ValueError(f"no declared StandsFor relation: {secondary!r} -> {primary!r}")
    alias = _ident(primary_alias, "primary_alias")
    col = _q(_ident(rel.link, "link column"))
    sec_tbl = _rel(schema, rel.secondary)
    return (f"NOT EXISTS (SELECT 1 FROM {sec_tbl} _sf "
            f"WHERE _sf.{col} = {alias}.handle)")


def gaps(views: Mapping[str, Any]) -> list[str]:
    """Contract validation for ``STANDS_FOR`` against the registered ``views``: empty when
    every declaration names valid views, a real link/handle column, a known authoritative
    side, no duplicates and a plain explanation."""
    bad: list[str] = []
    seen: set[tuple[str, str]] = set()
    for s in STANDS_FOR:
        pair = (s.secondary, s.primary)
        if pair in seen:
            bad.append(f"duplicate StandsFor {pair}")
        seen.add(pair)
        if s.secondary == s.primary:
            bad.append(f"self-twin {s.secondary}")
        if s.secondary not in views:
            bad.append(f"unknown secondary view {s.secondary!r}")
        if s.primary not in views:
            bad.append(f"unknown primary view {s.primary!r}")
        if s.secondary in views and s.link != "handle":
            col = views[s.secondary].col(s.link)
            if col is None or col.kind != "text":
                bad.append(f"{s.secondary}.{s.link}: not a text handle column")
        if s.authoritative not in AUTHORITATIVE:
            bad.append(f"{s.secondary}->{s.primary}: bad authoritative {s.authoritative!r}")
        if len(s.why.strip()) < MIN_WHY:
            bad.append(f"{s.secondary}->{s.primary}: explanation too short")
    return bad
