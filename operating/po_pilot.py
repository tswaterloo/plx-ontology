"""Which purchase orders are BC pilot orders: one rule, the purchase order view's ``pilot``
column (``business_views_supply.pilot_po``: held in Business Central and issued by no other
system), read by every late-PO check (the ``po_late``/``po_due``/``po_undated`` alerts through
the late_purchase_orders measure or this fragment, the late list, the sidebar's late by
supplier), the supplier page and the supplier lead-time tile, so none carries a second
filter of its own."""

from __future__ import annotations

SYSTEMS_OF_RECORD = ("sage", "filemaker")
# what a pilot order is, said on its row wherever one is listed
PILOT_WORDS = ("Business Central pilot order: BC issued it and no other system did (where it is "
               "held is its systems, a Portal copy possible), so it is left out of late lists "
               "and counts.")


def bc_pilot_po_sql(alias: str = "purchase_orders") -> str:
    """SQL true for a BC pilot purchase order: the view's ``pilot`` (an order another system
    issued counts as an order and is left out of nothing); unknown: not a pilot order.
    ``alias``: the row's alias in the FROM (the bare view name when it has none). Read
    through the row's JSON, as the page reads read a column a table built before it lacks,
    so a table from before the column (migration 0095 adds it on deploy) reads no pilot
    rather than failing the page."""
    return f"coalesce((to_jsonb({alias}) ->> 'pilot')::boolean, false)"


def bc_pilot_record_sql(system_col: str) -> str:
    """SQL true for a record only BC holds (its ``system`` is 'bc', a system that is no
    system of record): BC pilot data, ranked after the systems of record in a search."""
    return f"({system_col} = 'bc' AND 'bc' NOT IN ({', '.join(repr(x) for x in SYSTEMS_OF_RECORD)}))"


def bc_pilot_object_sql(object_id_col: str) -> str:
    """SQL true for an object id of a BC binding (``Type:bc.<table>:<key>``): BC's own copy,
    the pilot's, ranked after the system of record's of the same name or number."""
    return f"({object_id_col} ~ '^[^:]+:bc[.]')"


def is_bc_pilot_object(object_id: str | None) -> bool:
    """The same rule for one object id (``bc_pilot_object_sql``)."""
    head, _, rest = (object_id or "").partition(":")
    return bool(head) and rest.startswith("bc.")
