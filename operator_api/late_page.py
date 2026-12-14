"""The purchase orders past their date, one read: the count, the page, every group they fall
into and what the count leaves out, in ONE transaction through the door, so Home's card and
the "see all" list state the same numbers and the date groups add up to the total.

These are CANDIDATES with their facts, never a verdict (12-08 owner: the views state facts; the
model, asked, or the person, filtering by the facts, decides what is really late). Each order
is in exactly one date group: the date it is past (``date_basis``: a requested date, a line's
expected date or a supplier's promise: only dates a system stated, never one worked out).
QUIET (``stale=True``: no receipt, record change or message since its date) is a fact and a
filter: those orders stay in the count and the list, and are counted again as a sub-group.
Orders the measure leaves out by default (its stated exclusions, a pilot order) are counted and
said, never listed. ``late_pos`` keeps the three-part answer its callers read."""
from __future__ import annotations

from typing import Any, NamedTuple, Optional

from . import models as m

# how an order's date basis reads as a group (``operating.po_status.date_basis``'s values); a
# basis not named here is shown as its own words, never dropped or folded into another group
BASIS_LABELS = {
    "header_requested_date": "Past the order's requested date",
    "line_expected_date": "Past a line's expected date",
    "supplier_promised_date": "Past the supplier's promised date",
}
NO_BASIS = "Past a date, no date basis recorded"
STALE_LABEL = "Of these, nothing recorded since the date (no receipt, change or message)"
UNPLACED = "Not placed in a group"


class LatePage(NamedTuple):
    total: int
    items: list[m.LatePo]
    as_of: Optional[str]
    buckets: list[m.LateBucket]


def basis_label(basis: Optional[str]) -> str:
    if not basis:
        return NO_BASIS
    return BASIS_LABELS.get(basis) or basis.replace("_", " ").capitalize()


def buckets_of(rows: list[dict[str, Any]], total: int, left_out: dict[str, Any]
               ) -> list[m.LateBucket]:
    """The groups of the orders past their date: by date basis (they add up to the count, an
    order the groups do not place said as such), the quiet sub-count (a fact about some of
    them, inside the count), and what the measure left out by default."""
    from operating import measures
    live: dict[str, int] = {}
    quiet = 0
    for r in rows:
        n = int(r["late"])
        if r["stale"]:
            quiet += n
        key = str(r["date_basis"] or "")
        live[key] = live.get(key, 0) + n
    order = list(BASIS_LABELS)
    out = [m.LateBucket(id=k or "none", label=basis_label(k or None), count=n, kind="listed")
           for k, n in sorted(live.items(), key=lambda e: (order.index(e[0]) if e[0] in order
                                                           else len(order), e[0]))]
    placed = sum(b.count for b in out)
    if placed != total:
        out.append(m.LateBucket(id="unplaced", label=UNPLACED, count=abs(total - placed),
                                kind="listed"))
    out.append(m.LateBucket(id="stale", label=STALE_LABEL, count=quiet, kind="no_sign_of_life"))
    held = {str(p["id"]): p
            for p in measures.parameters_of(measures.measures()["late_purchase_orders"])}
    for pid, n in left_out.items():
        p = held.get(str(pid), {"id": str(pid)})
        out.append(m.LateBucket(id=str(pid),
                                label=f"Left out by default: {measures.parameter_name(p)}",
                                count=int(n or 0), kind="left_out",
                                note=str(p.get("says") or "") or None))
    return out


def late_page(backend: Any, reader: Any, *, offset: int = 0, limit: int = 25,
              stale: bool = False) -> LatePage:
    """The orders past their date (``stale``: only the quiet ones, a filter) from ``offset``,
    with every group's count, from one transaction. Read from the purchase orders' own view
    (the late measure: a list of facts, never a judgement; the late-PO alert rule is
    retired, 12-09), as of the view's build."""
    from . import page_sql as q
    from . import po_closing
    base = "late_po"
    pre = base + ("_stale" if stale else "")
    gone = po_closing.params(backend, reader)
    rows, ids = q.read(backend, reader, [
        {"name": f"{pre}_count", "params": gone},
        {"name": f"{pre}_list", "params": {**gone, "limit": limit, "offset": offset}},
        {"name": f"{base}_buckets", "params": gone},
        {"name": "late_po_left_out", "params": {"closed": gone["closed"]}},
        {"name": "views_as_of"}], ids=True)
    built = [r.get("built_at") for r in rows["views_as_of"] if r.get("view") == "purchase_orders"]
    as_of = q._iso(built[0]) if built else None
    total = int(rows[f"{pre}_count"][0]["late"])
    left_out = dict(rows["late_po_left_out"][0]) if rows["late_po_left_out"] else {}
    # the date groups add up to the whole count, the quiet ones included
    live_total = total if not stale else int(sum(int(r["late"]) for r in rows[f"{base}_buckets"]))
    return LatePage(total, [q.late_po(r, ids, stale=stale) for r in rows[f"{pre}_list"]], as_of,
                    buckets_of(rows[f"{base}_buckets"], live_total, left_out))


def late_pos(backend: Any, reader: Any, *, offset: int = 0, limit: int = 25, stale: bool = False
             ) -> tuple[int, list[m.LatePo], Optional[str]]:
    """(every PO past its date the reader may see that is not closed here, the page of them from
    ``offset``, the views' as-of); ``stale``: only the quiet ones (``operating.page_reads.QUIET``:
    nothing recorded since the date), a filter within the same list."""
    got = late_page(backend, reader, offset=offset, limit=limit, stale=stale)
    return got.total, got.items, got.as_of
