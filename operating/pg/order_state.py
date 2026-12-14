"""What an open sales order's own records say is still owed, and nothing more.

``open_state`` is a FACT column of the order view (``business_views``, ``sales_orders``), never
a judgment of whether anyone is still working the order (12-08 owner: the views clean and
state facts; the model decides "stale", "still open" or "late" when asked, from the facts):

* ``outstanding``: the order is open and no line states that nothing is left to ship;
* ``nothing_outstanding``: every line states nothing left to ship (the header is open, the
  goods are not owed);
* ``copy_of_record`` (set on the rows after, ``mark_copies``): the same order as an order of
  record, counted once as that order (cleaning: twins once).

The facts a reader judges an order with stand beside it on the row: ``last_activity`` (the
newest order, invoice or shipment day), ``days_since_activity``, ``required_date`` and why it
may be empty, ``days_late`` (as_of minus required_date) and ``settle_days`` (a reference
statistic of the data: how long 99% of closed orders took to be invoiced). No row is hidden
or relabelled by them. Before 12-08 the view called an order quiet for longer than
``settle_days`` "stale" and every count dropped it (258 of 752 open orders, 47 of them past
their required date)."""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:
    from operating.pg.business_views import Order

OUTSTANDING = "outstanding"
NOTHING_OUTSTANDING = "nothing_outstanding"
COPY_OF_RECORD = "copy_of_record"
# the facts that take an open order out of an open or late count by default: nothing is owed
# on it, or it is another system's copy of an order of record (counted as that order)
NOT_OWED = (NOTHING_OUTSTANDING, COPY_OF_RECORD)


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
    served data 11-23: 121 days for 72.8k closed Sage orders). A reference statistic shown on
    each row; nothing is decided by it. None under ``SETTLE_MIN_ORDERS`` such orders."""
    spans = sorted((o.last_invoice - o.ordered_on).days for o in orders
                   if o.status == "closed" and o.last_invoice and o.ordered_on
                   and o.last_invoice >= o.ordered_on)
    if len(spans) < SETTLE_MIN_ORDERS:
        return None
    return max(SETTLE_FLOOR_DAYS, spans[min(len(spans) - 1, int(len(spans) * SETTLE_SHARE))])


def open_state(order: "Order") -> str | None:
    """What an open order's lines say is owed: ``nothing_outstanding`` when every line states
    nothing left to ship, else ``outstanding`` (an order no line states anything for is
    outstanding: unstated is never "nothing owed"). Not open: None."""
    if order.status != "open":
        return None
    if order.outstanding is not None and order.outstanding <= 0:
        return NOTHING_OUTSTANDING
    return OUTSTANDING


def is_owed(state: Any) -> bool:
    """Whether an open order's stored ``open_state`` leaves it owed (counted open, and late
    when past its required date): any state but nothing owed or a copy. A table built before
    12-08 stores ``live`` or ``stale``: both are owed here (stale was a judgment, never a
    fact), so every reader is right on both layouts."""
    return str(state or "").strip().lower() not in NOT_OWED


def owed_sql(alias: str) -> str:
    """SQL true when the open sales order ``alias`` is owed (``is_owed``): the one text every
    SQL reader (measures, alerts, pages) uses, right on both layouts."""
    return (f"(coalesce(to_jsonb({alias}) ->> 'open_state', '') NOT IN "
            f"('{NOTHING_OUTSTANDING}', '{COPY_OF_RECORD}'))")
