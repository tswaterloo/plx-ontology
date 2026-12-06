"""The Schedule page's guarded schema check and the reads the catalogue measures define.

The loader's sales and purchase order statements mark each row with the measures' own
conditions (``open_orders``, ``late_orders``, ``open_purchase_orders``,
``late_purchase_orders``: one definition, never a second rule here), and ``read_late_orders``
runs ``late_orders`` and its stated exclusions as the reader's guarded views stand. Every
statement reads a guarded ``*_sql``/``*_page`` schema only (``validate_guarded_schema``, fail
closed). ``operating.schedule_productivity`` builds the page from these rows and re-exports
these names.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from operating.pg import row_reads
from operating.po_pilot import bc_pilot_po_sql

# the Schedule page's log: a failed late_orders read is logged where the page logs
LOG = logging.getLogger("operating.schedule_productivity")

# Guarded schema validation: allow only `<biz>_sql` or `<biz>_page` identifiers.
_GUARDED_SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{0,58}_(?:sql|page)$")


def validate_guarded_schema(schema: str) -> str:
    """Validate that ``schema`` is a guarded ``*_sql`` or ``*_page`` identifier (fail closed)."""
    s = str(schema or "").strip()
    if not _GUARDED_SCHEMA_RE.fullmatch(s):
        raise ValueError(
            f"schedule_productivity requires a guarded *_sql/*_page schema, got {schema!r}"
        )
    return s


def _governed(text: str) -> str:
    """A measure's condition inside a statement sent with %s parameters."""
    return text.replace("%", "%%")


# open orders past their required date that ``late_orders`` does not count (its where reads
# the order's own ``days_late``): left out of every late list, so said beside it with a count
PAST_DATE_NOT_LATE = "past_date_not_late"
PAST_DATE_NOT_LATE_SAYS = ("open orders past their required date that late_orders does not count "
                           "(the order records no days late)")


def open_orders_sql(schema: str) -> str:
    """The sales orders the ``open_orders`` measure sorts (the ones it counts and the ones
    its stated exclusions leave out: copies, order-entry forms, not live), each marked by
    whether ``open_orders`` (``counted_open``) and ``late_orders`` (``counted_late``) count
    it, over the guarded view named as the measures name it."""
    from operating import measures as ms
    schema = validate_guarded_schema(schema)
    return f"""
        SELECT order_number, customer, order_date, required_date, required_date_note, status, open_state,
               days_late, last_activity, value, value_currency, salesperson, of_record,
               source_systems, handle, to_jsonb(sales_orders) ->> 'undated' AS undated,
               coalesce({_governed(ms.where_sql("open_orders"))}, false) AS counted_open,
               coalesce({_governed(ms.where_sql("late_orders"))}, false) AS counted_late
        FROM {schema}.sales_orders
        WHERE {_governed(ms.base_where_sql("open_orders"))} OR {_governed(ms.base_where_sql("late_orders"))}
        ORDER BY days_late DESC NULLS LAST, required_date ASC NULLS LAST, order_number ASC
        """


def po_blockers_sql(schema: str) -> str:
    """The purchase orders ``late_purchase_orders`` counts and the open ones
    (``open_purchase_orders``) with no supplier promised date ordered on or before the first
    parameter (unconfirmed), each marked ``counted_late``; at most the second parameter."""
    from operating import measures as ms
    schema = validate_guarded_schema(schema)
    late_w = _governed(ms.where_sql("late_purchase_orders"))
    open_w = _governed(ms.where_sql("open_purchase_orders"))
    pilot = bc_pilot_po_sql()
    return f"""
        SELECT po_number, supplier, order_date, requested_date, promised_date,
               status, verdict, verdict_reason, days_late, total, total_currency,
               purchaser, {pilot} AS pilot, source_systems, handle,
               coalesce({late_w}, false) AS counted_late
        FROM {schema}.purchase_orders
        WHERE {late_w}
           OR ({open_w} AND promised_date IS NULL AND order_date IS NOT NULL AND order_date <= %s)
        ORDER BY days_late DESC NULLS LAST,
                 coalesce(promised_date, requested_date, order_date) ASC NULLS LAST,
                 po_number ASC
        LIMIT %s
        """


def inbound_pos_sql(schema: str) -> str:
    """The open purchase orders (``open_purchase_orders``), each marked by whether
    ``late_purchase_orders`` counts it (``counted_late``)."""
    from operating import measures as ms
    schema = validate_guarded_schema(schema)
    pilot = bc_pilot_po_sql()
    return f"""
        SELECT po_number, supplier, order_date, requested_date, promised_date, status,
               verdict, total, total_currency, purchaser, {pilot} AS pilot, handle,
               coalesce({_governed(ms.where_sql("late_purchase_orders"))}, false) AS counted_late
        FROM {schema}.purchase_orders
        WHERE {_governed(ms.where_sql("open_purchase_orders"))}
        """


def read_late_orders(pg: Any) -> dict[str, Any]:
    """The late sales orders as the catalogue measure ``late_orders`` counts them (its own
    statement, ``measures.statement``) and what it leaves out (``measures.excluded_statements``:
    one count per parameter left off, said in the parameter's words), run on ``pg`` as it
    stands: inside ``scoped_read`` the search path is the reader's guarded views, so the counts
    are the ones that reader is shown on Home and Insights. One definition: no second rule
    here. A read that fails is logged and returned as ``count`` None with ``error`` (the page
    says it was not counted), never a 0."""
    from operating import measures as ms
    entry = ms.measures().get("late_orders") or {}
    out: dict[str, Any] = {"count": None, "left_out": [], "definition": entry.get("definition"),
                           "version": entry.get("version")}
    try:
        with pg.transaction():   # a savepoint: a failed count leaves the page's read usable
            sql, _cite = ms.statement("late_orders", unchecked=True)
            cur = pg.execute(row_reads.resolve_on(pg, sql))
            cols = [d.name for d in (cur.description or ())]
            rows = cur.fetchall()
            out["count"] = int(rows[0][cols.index("value")]) if len(rows) == 1 else None
            for p, xsql in ms.excluded_statements("late_orders"):
                xcur = pg.execute(row_reads.resolve_on(pg, xsql))
                said = ms.excluded_of(p, [d.name for d in (xcur.description or ())],
                                      xcur.fetchall())
                out["left_out"].append({"parameter": said["parameter"], "says": said["says"],
                                        "n": said["n"]})
    except Exception as exc:  # noqa: BLE001 - said on the page, logged with its cause
        LOG.warning("late_orders measure could not be read for the schedule: %r", exc)
        out.update(count=None, left_out=[], error="not counted")
    return out
