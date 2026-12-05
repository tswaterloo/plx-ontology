"""An open sales order's state, one rule and every reader of it.

The rule (``open_state``) is the order view's (``business_views``, ``sales_orders``): an open
order is live while work on it (an order, invoice or shipment day: ``last_activity``) or its
required date falls within the time closed orders take (``settle_days_of``); an undated order
is judged by its work alone and says so (``undated``), never silently live.

Its readers read the stored ``open_state``. A table built before this rule (no ``undated``
column: the window between a code landing and the view's rebuild) keeps the old cuts, so a
reader is right on both layouts (``stale_sql``; a row read with its ``undated``: NULL on an
open order is the old layout)."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from operating.pg.business_views import Order


def last_activity(order: "Order", as_of: dt.date) -> dt.date | None:
    """The newest day the records show work on the order (``Order.activity``) up to
    ``as_of``: a day after it is no work yet."""
    return max((d for d in order.activity if d <= as_of), default=None)


SETTLE_MIN_ORDERS = 200      # closed orders needed before their pace says anything
SETTLE_SHARE = 0.99          # the share of closed orders that were fully invoiced within it
SETTLE_FLOOR_DAYS = 30


def settle_days_of(orders: Iterable["Order"]) -> int | None:
    """How long closed orders take: the days from order to last invoice that
    ``SETTLE_SHARE`` of the closed orders that state both were done within (measured on the
    served data 11-23: 121 days for 72.8k closed Sage orders). None under
    ``SETTLE_MIN_ORDERS`` such orders: no pace, so no order is called stale."""
    spans = sorted((o.last_invoice - o.ordered_on).days for o in orders
                   if o.status == "closed" and o.last_invoice and o.ordered_on
                   and o.last_invoice >= o.ordered_on)
    if len(spans) < SETTLE_MIN_ORDERS:
        return None
    return max(SETTLE_FLOOR_DAYS, spans[min(len(spans) - 1, int(len(spans) * SETTLE_SHARE))])


def open_state(order: "Order", required: dt.date | None, as_of: dt.date,
               settle_days: int | None) -> str | None:
    """Whether an open order is still going, decided from what every order has: the newest
    day the records show work on it (``last_activity``) and, when it has one, the date the
    customer asked for (``required``: a promised day keeps an order going until it passes).

    * ``nothing_outstanding``: every line states nothing left to ship (the header is open,
      the goods are not owed);
    * ``stale``: nothing shows it alive for longer than closed orders take to finish
      (``settle_days``): neither work nor its required date within that time, or no dated
      work and no required date at all (nothing shows it is alive). An undated order is
      judged by its work alone: no required date never makes it live;
    * ``live``: otherwise (an undated live order is open and ``undated``, never late).

    Without a pace (``settle_days`` None: too few closed orders) no order is called stale.
    Not open: None. ``copy_of_record`` is set after, on the rows (``mark_copies``)."""
    if order.status != "open":
        return None
    if order.outstanding is not None and order.outstanding <= 0:
        return "nothing_outstanding"
    if settle_days is None:
        return "live"
    alive = max((d for d in (last_activity(order, as_of), required) if d), default=None)
    if alive is None or (as_of - alive).days > settle_days:
        return "stale"
    return "live"


def rebuilt_sql(alias: str) -> str:
    """SQL true when the sales-order row ``alias`` is of a table this rule built (it carries
    ``undated``); false for a table built before it."""
    return f"(to_jsonb({alias}) ? 'undated')"


def legacy_late_sql(rel: str, day: str, days: object) -> str:
    """SQL true when the late sales order ``rel`` is a legacy artifact on a table built before
    the rule: over ``days`` late, its required (else order) day more than ``days`` before
    ``day``. Never on a rebuilt table, where the stored open_state the late_orders measure
    reads has judged it. Read as ``NOT legacy_late_sql(...)`` by every late-order list."""
    return (f"(NOT {rebuilt_sql(rel)} AND {rel}.days_late > {days} AND "
            f"coalesce({rel}.required_date, {rel}.order_date) < {day} - {days})")


def stale_sql(alias: str, last_invoice: str) -> str:
    """SQL true when the open sales order ``alias`` is stale, on either layout: the stored
    ``open_state`` of a rebuilt table; on a table built before the rule (whose open_state
    calls every undated order live) the old cuts: no order, required or invoice day
    (``last_invoice``, the newest invoice billing it) within ``{p[active]}`` days, its
    order and required days older than ``{p[stale]}`` days, or a copy no day dates at all.
    A statement of the alert runner, whose parameters (``{p[day]}`` and those two) it reads."""
    dates = f"{alias}.order_date, {alias}.required_date"
    return (f"(CASE WHEN {rebuilt_sql(alias)} THEN coalesce(to_jsonb({alias}) ->> "
            f"'open_state', '') = 'stale' ELSE coalesce(greatest({dates}, {last_invoice}) "
            "< {p[day]}::date - {p[active]}, false) "
            f"OR coalesce(greatest({dates}) < {{p[day]}}::date - {{p[stale]}}, false) "
            f"OR (greatest({dates}, {last_invoice}) IS NULL AND {alias}.of_record IS FALSE) END)")

