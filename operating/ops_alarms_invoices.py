"""``invoice_lines_reconcile`` (``operating.ops_alarms``, high): every invoice's lines sum to
its subtotal.

The revenue figures (the ``revenue`` measure, the Insights card, Ask) sum
``biz.sales_invoice_lines``; an invoice whose lines are missing or short undercounts them
and nothing else shows it (11-25: 22 Sage lines were served with no invoice, 174,261.09 of
November revenue missing until Vince saw the card). Per invoice of ``biz.sales_invoices``
(Sage and Business Central), its lines' revenue must sum, in the invoice's currency, to
its subtotal, to the cent: true of 81,948 of 81,951 invoices on 12-01, the three others
being that defect. An invoice with no lines, a line of unknown revenue or one in another
currency disagrees too.

An invoice's lines and header can be served a delta cycle apart, so an invoice is alarmed
once it has disagreed for longer than ``served_lag_hours`` (the owner's line for data to
fall behind unnoticed); when each was first seen disagreeing is kept in the alarm state
(``held["invoice_lines"]``). Disagreeing invoices still inside that time are counted in
the detail, never dropped. A read that fails, or that sees no invoice at all, is unknown
and says why; never ok.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from .ops_health import Check, _check, _parse
from .prose_style import some_of

NAME = "invoice_lines_reconcile"
LABEL = "Invoice lines match their invoices"
HELD_KEY = "invoice_lines"
NAMED = 5   # invoice numbers named in the banner line; the count and gap cover all

# per invoice: its subtotal, and its lines' count, revenue sum, unpriced lines and currencies
SQL = """
WITH l AS (SELECT invoice_handle, count(*) AS n, count(revenue) AS priced,
                  sum(revenue) AS revenue, count(DISTINCT revenue_currency) AS currencies,
                  min(revenue_currency) AS currency
           FROM biz.sales_invoice_lines GROUP BY invoice_handle)
SELECT (SELECT count(*) FROM biz.sales_invoices) AS invoices,
       s.handle, s.invoice_number, {pilot:s} AS pilot, s.subtotal, s.subtotal_currency,
       coalesce(l.n, 0) AS n, l.priced, l.revenue, l.currencies, l.currency
FROM biz.sales_invoices s LEFT JOIN l ON l.invoice_handle = s.handle
WHERE l.n IS NULL OR l.priced < l.n OR l.currencies > 1
   OR l.currency IS DISTINCT FROM s.subtotal_currency
   OR l.revenue IS DISTINCT FROM s.subtotal
UNION ALL
SELECT (SELECT count(*) FROM biz.sales_invoices), NULL, NULL, NULL, NULL, NULL, NULL, NULL,
       NULL, NULL, NULL
"""


def read(dsn: Optional[str]) -> tuple[int, list[dict[str, Any]]]:
    """(invoices read, the invoices whose lines disagree with their subtotal)."""
    import psycopg  # optional
    with psycopg.connect(dsn or "postgresql:///plx", connect_timeout=5) as conn:
        conn.execute("SET statement_timeout = '120s'")
        from .measures import fill
        from .pg import row_reads
        rows = conn.execute(row_reads.resolve_on(conn, fill(SQL), "biz")).fetchall()
    total = int(rows[-1][0]) if rows else 0
    names = ("handle", "invoice_number", "pilot", "subtotal", "currency", "lines", "priced",
             "revenue", "currencies", "lines_currency")
    return total, [dict(zip(names, r[1:])) for r in rows if r[1] is not None]


def _why(row: dict[str, Any]) -> str:
    if not row["lines"]:
        return "no lines"
    if (row["priced"] or 0) < row["lines"]:
        return "a line of unknown revenue"
    if (row["currencies"] or 0) > 1 or row["lines_currency"] != row["currency"]:
        return "lines in another currency"
    return "lines short" if (row["revenue"] or 0) < (row["subtotal"] or 0) else "lines over"


def invoice_line_checks(dsn: Optional[str], now: datetime, t: dict[str, float],
                        held: Optional[dict[str, Any]],
                        reader: Any = read) -> list[Check]:
    """The one check; ``held``: the alarm state kept between passes (None: no grace, every
    disagreeing invoice counts at once, said)."""
    grace_h = float(t["served_lag_hours"])
    try:
        total, rows = reader(dsn)
    except Exception as exc:  # noqa: BLE001 - said as unknown with the error, never ok
        check = _check(NAME, None, 0, None, "invoices",
                       f"not checked: {type(exc).__name__}: {str(exc)[:200]}")
        check["level"] = "high"
        return [check]
    if not total:
        check = _check(NAME, None, 0, None, "invoices",
                       "no invoice readable in biz.sales_invoices (view empty or hidden)")
        check["level"] = "high"
        return [check]
    unknown = [r for r in rows if r["subtotal"] is None]   # nothing to compare with
    rows = [r for r in rows if r["subtotal"] is not None]
    seen = held.get(HELD_KEY) if held is not None else None
    seen = dict(seen) if isinstance(seen, dict) else {}
    stamp = now.isoformat()
    first = {r["handle"]: seen.get(r["handle"]) or stamp for r in rows}
    if held is not None:
        held[HELD_KEY] = first   # invoices that agree again leave it
    old, young = [], 0
    for row in rows:
        since = _parse(first[row["handle"]]) if held is not None else None
        if held is None or since is None or (now - since).total_seconds() > grace_h * 3600:
            old.append(row)
        else:
            young += 1
    gap: dict[str, Decimal] = {}
    for row in old:
        cur = row["currency"] or "?"
        gap[cur] = gap.get(cur, Decimal(0)) + Decimal(row["subtotal"] or 0) - Decimal(
            row["revenue"] or 0)
    kinds: dict[str, int] = {}
    for row in old:
        kinds[_why(row)] = kinds.get(_why(row), 0) + 1
    parts = []
    span = (f" for over {grace_h * 60:.0f} min" if held is not None
            else " (no alarm state: no grace applied)")
    if old:
        parts.append(f"{len(old)} of {total} invoices disagree with their lines{span} ("
                     + ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) + "); "
                     + ", ".join(f"{c} {v:,.2f}" for c, v in sorted(gap.items()))
                     + " not in the lines: "
                     + some_of([f"{r['invoice_number']}{' (BC)' if r['pilot'] else ''}"
                                for r in old], NAMED))
    elif young:
        parts.append(f"none of {total} invoices disagrees with its lines{span}")
    else:
        parts.append(f"all {total - len(unknown)} invoices' lines sum to their subtotal"
                     if unknown else f"all {total} invoices' lines sum to their subtotal")
    if unknown:
        parts.append(f"{len(unknown)} of unknown subtotal, not compared: "
                     + some_of([f"{r['invoice_number']}{' (BC)' if r['pilot'] else ''}"
                                for r in unknown], NAMED))
    if young:
        parts.append(f"{young} disagreeing for under {grace_h * 60:.0f} min (lines and "
                     "invoice can be served a delta cycle apart; alarmed after that)")
    check = _check(NAME, len(old), 0, bool(old), "invoices", "; ".join(parts))
    check["level"] = "high"
    return [check]
