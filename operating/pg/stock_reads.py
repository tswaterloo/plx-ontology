"""The one read of on-hand stock for the readers that work from typed-graph objects (the
proactive detectors and the autopilot handlers), taken from the business views that state it.

Stock on hand is defined once (``business_views_stock``: Sage, else FileMaker, else the Portal
warehouse, never Business Central's own field; an item or lot no source states has no figure,
never 0; units are never mixed) and published as ``biz.stock`` (per item) and ``biz.lots`` (per
lot, with its state judged on the day it is read: ``record_lists.LOT_STATE_SQL``). A reader of
the raw ``quantity_on_hand`` of a ``Product`` or ``InventoryLot`` object would state another
number than Home does, so this module is their one way to ask: ``stated`` answers, per object
id, the figure the views state, shaped as the row a store read gives (``value``, ``unit``,
``l1_handle``, ``markings``) so the readers' citations and units work unchanged.

What is left out, as the views' readers leave it out:

* a row no reader of the AI may open (``blocked``, record or document markings), and a figure
  whose own column carries a marking or a further requirement: the readers cite the figure,
  so only a figure every reader of the item may read is returned;
* a BC pilot or test record (``measures.pilot_or_test_sql``);
* a figure the views do not state (NULL: no source, mixed units) is absent, never 0;
* an expired lot (its state read now), which has nothing available.

A store that is not Postgres holds no business views: nothing is stated there."""

from __future__ import annotations

from contextlib import nullcontext
from decimal import Decimal
import json
import re
from typing import Any, Iterable, Mapping

from operating import measures, record_lists
from operating.pg import view_reads as vr
from operating.pg.view_reads import READABLE, readable  # noqa: F401  (re-exported for callers)

ITEM, LOT = "item", "lot"
# the stated quantity column of each view, and the property name the readers ask it by
_QUANTITY = {ITEM: "on_hand", LOT: "remaining_quantity"}
_UNIT = {ITEM: "on_hand_unit", LOT: "remaining_unit"}
_VIEW = {ITEM: "stock", LOT: "lots"}
PROP = "quantity_on_hand"


def _sql(kind: str, object_type: str | None, listed: bool, require_quantity: bool = True) -> str:
    view, quantity, unit = _VIEW[kind], _QUANTITY[kind], _UNIT[kind]
    extra = ((f" AND starts_with(u.oid, '{object_type}:')" if object_type else "")
             + (f" AND b.{quantity} IS NOT NULL" if require_quantity else ""))
    return (
        f"SELECT u.oid, b.{quantity}, b.{unit}, l.cites -> '{quantity}' ->> 0, "
        # a lot's date and state are the definition's (its expiry falls back to the receipt
        # line's, a placeholder reads as none); a date whose own column is marked is not stated
        + (record_lists.lot_state_sql("b.status", "b.expiry_date") + ", "
           + vr.open_col("expiry_date", "b.expiry_date::text") + ", l.cites -> 'expiry_date' ->> 0 "
           if kind == LOT else "b.status, NULL, NULL ")
        + vr.from_view(view, quantity, by_oids=listed, unnest_oids=True, extra=extra))


def stated(conn: Any, kind: str, object_ids: Iterable[str] | None = None, *,
           object_type: str | None = None,
           require_quantity: bool = True) -> dict[str, dict[str, Any]]:
    """Object id -> the figure the business views state for the record it names (``kind``:
    ``ITEM`` for an item's stock on hand, ``LOT`` for a lot's remaining quantity), as a row
    ``{object_id, property, value, unit, l1_handle, markings, currency, state, expiry,
    expiry_handle}``. A lot's ``expiry`` and ``state`` are the definition's (the receipt line's
    date when the lot states none, the state judged on the day); ``expiry`` is None when none is
    stated. ``require_quantity`` False also answers a lot whose quantity no ledger states
    (``value`` None, never 0), for a reader that needs only its date and state.
    ``object_ids`` None: every object of ``object_type`` (a type prefix of the id) the views
    state. An object the views state nothing for is absent. Every object id of a view row's lineage
    (the copies of one item across systems) answers with that row's one figure."""
    if object_type is not None and not re.fullmatch(r"[A-Za-z]+", object_type):
        raise ValueError(f"invalid object type: {object_type!r}")
    ids = None if object_ids is None else sorted({i for i in object_ids if i})
    if ids == [] or not getattr(conn, "postgres", False):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for oid, value, unit, handle, state, expiry, expiry_handle in conn.execute(
            _sql(kind, object_type, ids is not None, require_quantity),
            (json.dumps(ids),) if ids is not None else ()):
        if (value is None and require_quantity) or (kind == LOT and state == "expired"):
            continue
        out.setdefault(oid, {
            "object_id": oid, "property": PROP, "value": vr.money_text(value),
            "unit": unit, "l1_handle": handle, "markings": "[]", "currency": None, "state": state,
            "expiry": expiry, "expiry_handle": expiry_handle})
    return out


def _expired_sql(schema: str, many: bool) -> str:
    lots = f"{schema}.lots" if schema else "lots"
    keys, who = (("product_handle AS handle, ", "product_handle = ANY(string_to_array("
                  "%(handles)s, E'\\n'))") if many else ("", "product_handle = %(handle)s"))
    group = "product_handle, remaining_unit" if many else "remaining_unit"
    return (f"SELECT {keys}remaining_unit AS unit, sum(remaining_quantity::numeric) AS quantity "
            f"FROM {lots} WHERE {who} AND remaining_quantity::numeric > 0 AND "
            + record_lists.lot_state_sql(f"{lots}.status", f"{lots}.expiry_date") + " = 'expired' "
            f"AND NOT {measures.pilot_or_test_sql(lots)} GROUP BY {group} "
            f"ORDER BY {group} NULLS LAST")


def expired_in_lots_sql(schema: str = "") -> str:
    """SQL (parameter ``%(handle)s``: the item's handle) for the quantity the item's lots hold
    that read as expired today, per unit: ``unit``, ``quantity``. It reads the lots view as
    the reader's door shows it (``schema``: that view's schema, else the search path), so the
    door's access and column markings apply to it as to the stock beside it, and it states
    the same state as every lot list (``record_lists.lot_state_sql``). A lot with no stated
    quantity, a pilot or test lot and an unexpired lot add nothing; units are never added."""
    return _expired_sql(schema, False)


def expired_in_lots_by_handle_sql(schema: str = "") -> str:
    """``expired_in_lots_sql`` for many items at once (parameter ``%(handles)s``: their handles,
    one per line, ``handles_text``): ``handle``, ``unit``, ``quantity`` per item and unit, the
    same lots, state, exclusions and door, in one statement."""
    return _expired_sql(schema, True)


def handles_text(handles: Iterable[Any]) -> str:
    """The ``%(handles)s`` parameter: the distinct handles, one per line (a handle holding a
    line break is not one and is left out)."""
    return "\n".join(sorted({h for h in handles if isinstance(h, str) and h and "\n" not in h}))


def expired_words_by_handle(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Item handle -> ``expired_words`` of its rows from ``expired_in_lots_by_handle_sql``; an
    item with none expired (or whose sums are unreadable) is absent, never "0 ... expired"."""
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if row.get("handle"):
            grouped.setdefault(str(row["handle"]), []).append(row)
    said = {h: expired_words(r) for h, r in grouped.items()}
    return {h: w for h, w in said.items() if w}


def say_expired(pg: Any, rows: Iterable[dict[str, Any]], schema: str = "") -> None:
    """Add ``expired_in_lots`` ("12 kg in expired lots") to each product row that states an
    ``on_hand`` and has expired lots, in one read for all of them (``pg``: a Postgres
    connection through the reader's door). The figure itself is untouched. A read that fails
    leaves the rows as they were: the figure stands without the line."""
    held = [r for r in rows if r.get("on_hand") is not None and r.get("handle")]
    if not held:
        return
    try:
        with (pg.transaction() if hasattr(pg, "transaction") else nullcontext()):
            cur = pg.execute(expired_in_lots_by_handle_sql(schema),
                             {"handles": handles_text(r["handle"] for r in held)})
            names = [d[0] for d in cur.description or ()]
            said = expired_words_by_handle(dict(zip(names, r)) for r in cur.fetchall())
    except Exception:  # noqa: BLE001 - the figure stands without its expired line
        return
    for r in held:
        if r["handle"] in said:
            r["expired_in_lots"] = said[r["handle"]]


def expired_words(rows: Iterable[Mapping[str, Any]]) -> str | None:
    """The one line an item's stock figure carries when lots of it are expired, from
    ``expired_in_lots_sql`` rows: "12 kg in expired lots" (each unit listed, never added).
    The on-hand figure itself is unchanged (it counts those lots). None when there are none."""
    parts = []
    for row in rows:
        try:
            qty = Decimal(str(row.get("quantity")))
        except Exception:  # noqa: BLE001 - an unreadable sum states nothing
            continue
        if qty > 0:
            unit = str(row.get("unit") or "").strip()
            parts.append(" ".join(w for w in (format(qty.normalize(), "f"), unit) if w))
    if not parts:
        return None
    return (parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]) + \
        " in expired lots"


def as_values(rows: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """``stated``'s rows shaped as ``store.values`` gives them (``{object: {"props":
    {property: [row]}}}``), for the readers written over that shape."""
    return {oid: {"props": {PROP: [row]}} for oid, row in rows.items()}
