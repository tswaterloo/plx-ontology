"""Which purchase orders are BC pilot orders: one rule, the record class the measures leave out
(``measures.bc_pilot_sql``: BC-held and issued by no other system), read by every late-PO check
(the ``po_late``/``po_due``/``po_undated`` alerts through the late_purchase_orders measure or
this fragment, the late list, the sidebar's late by supplier), the supplier page and the
supplier lead-time tile, so none carries a second filter of its own. Every other record kind
(invoices, lines, receipts, shipments) asks the same ``bc_pilot_sql``."""

from __future__ import annotations

SYSTEMS_OF_RECORD = ("sage", "filemaker")
# what a pilot order is, said on its row wherever one is listed
PILOT_WORDS = ("Business Central pilot order: BC issued it and no other system did (where it is "
               "held is its systems, a Portal copy possible), so it is left out of late lists "
               "and counts.")


def bc_pilot_po_sql(alias: str = "purchase_orders") -> str:
    """SQL true for a BC pilot purchase order: ``measures.bc_pilot_sql`` of the row's alias in
    the FROM (the bare view name when it has none), so a count, a list and a flag read the same
    rows as ``open_purchase_orders``' bc_pilot parameter."""
    from operating import measures
    return measures.bc_pilot_sql(alias)


def pilot_column_sql(table: str) -> str:
    """A listed row's ``pilot`` column of any record kind, said by the record class
    (``measures.bc_pilot_sql``) as every other reader of a BC pilot record, never the raw flag."""
    from operating import measures
    return f"{measures.bc_pilot_sql(table)} AS pilot"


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
