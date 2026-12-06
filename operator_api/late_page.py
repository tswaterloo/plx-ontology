"""The late purchase orders' one read: the count, the page, every bucket the late orders fall
into and what the late count leaves out, in ONE transaction through the door, so Home's card
and the "see all" list state the same numbers and the groups add up to the total.

A late order is in exactly one group: the date it is late against (``date_basis``: a requested
date, a line's expected date, a supplier's promise, or an estimate worked out from a lead time),
or, whichever date, "no sign of life" (the stale group, listed apart: ``stale=True``). Orders the
late measure leaves out by default (its stated exclusions, a pilot order) are counted and said,
never listed. ``late_pos`` / ``alert_late_pos`` keep the three-part answer their callers read."""
from __future__ import annotations

from typing import Any, NamedTuple, Optional

from . import models as m

# how an order's date basis reads as a group (``operating.po_status.date_basis``'s values); a
# basis not named here is shown as its own words, never dropped or folded into another group
BASIS_LABELS = {
    "header_requested_date": "Late against the order's requested date",
    "line_expected_date": "Late against a line's expected date",
    "supplier_promised_date": "Late against the supplier's promise",
    "lead_time": "Estimated late from the order's lead time",
    "supplier_lead_time": "Estimated late from the supplier's item lead time",
}
NO_BASIS = "Late, no date basis recorded"
STALE_LABEL = "No sign of life"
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
    """The groups of the late orders: the listed ones by date basis (they add up to the late
    count, an order the groups do not place said as such), the no-sign-of-life group, and what
    the measure left out by default."""
    from operating import measures
    live: dict[str, int] = {}
    quiet = 0
    for r in rows:
        n = int(r["late"])
        if r["stale"]:
            quiet += n
        else:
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


def late_page(backend: Any, reader: Any, *, alerts: bool, offset: int = 0, limit: int = 25,
              stale: bool = False) -> LatePage:
    """The late orders of one group (``stale``: no sign of life) from ``offset``, with every
    group's count, from one transaction."""
    from . import page_sql as q
    from . import po_closing
    base = "alerts_late_po" if alerts else "late_po"
    pre = base + ("_stale" if stale else "")
    gone = po_closing.params(backend, reader)
    rows, ids = q.read(backend, reader, [
        {"name": f"{pre}_count", "params": gone},
        {"name": f"{pre}_list", "params": {**gone, "limit": limit, "offset": offset}},
        {"name": f"{base}_buckets", "params": gone},
        {"name": "late_po_left_out", "params": {"closed": gone["closed"]}},
        {"name": "alert_runs" if alerts else "views_as_of"}], ids=True)
    if alerts:
        fresh, ok = q.runs_state(rows["alert_runs"]).get("po_late", (False, None))
        if not fresh:
            raise q.alerts_stale("Late purchase orders", ok)
        as_of = q._iso(ok)
    else:
        built = [r.get("built_at") for r in rows["views_as_of"] if r.get("view") == "purchase_orders"]
        as_of = q._iso(built[0]) if built else None
    total = int(rows[f"{pre}_count"][0]["late"])
    left_out = dict(rows["late_po_left_out"][0]) if rows["late_po_left_out"] else {}
    live_total = total if not stale else int(sum(int(r["late"]) for r in rows[f"{base}_buckets"]
                                                 if not r["stale"]))
    return LatePage(total, [q.late_po(r, ids, stale=stale) for r in rows[f"{pre}_list"]], as_of,
                    buckets_of(rows[f"{base}_buckets"], live_total, left_out))


def late_pos(backend: Any, reader: Any, *, offset: int = 0, limit: int = 25, stale: bool = False
             ) -> tuple[int, list[m.LatePo], Optional[str]]:
    """(every late PO the reader may see that is neither closed nor probably closed, the page of
    them from ``offset``, the views' as-of); ``stale``: the late orders that show no sign of life
    instead (``operating.page_reads``: the two are complements)."""
    got = late_page(backend, reader, alerts=False, offset=offset, limit=limit, stale=stale)
    return got.total, got.items, got.as_of


def alert_late_pos(backend: Any, reader: Any, *, offset: int = 0, limit: int = 25,
                   stale: bool = False) -> tuple[int, list[m.LatePo], Optional[str]]:
    """``late_pos`` from the po_late alerts, as of the rule's last finished run; the rule not run
    within two refresh cycles: ``alerts_stale`` (raised), never the old list."""
    got = late_page(backend, reader, alerts=True, offset=offset, limit=limit, stale=stale)
    return got.total, got.items, got.as_of
