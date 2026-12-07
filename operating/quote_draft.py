"""A draft quote as a working object: the 80% the Workbench prepares and the person takes to
100% (Vince, 12-02 "malleable drafts").

A draft holds, for one customer and one product:

* **options**: the ways to make it (the product as last made, and each packaging variant
  filled from the same bulk, or a component swapped for another item), each a list of cost
  lines per unit with the record each cost comes from;
* **fixed costs** per order (freight, set-up), each the amount a cited record states or a
  figure the person gave (said so);
* **tiers**: order quantities, each priced at the target margin over the option's cost at
  that quantity (fixed costs spread over it), or at a price the person set;
* **the exchange rate** used (CAD per USD), with its source and date, and the other rates
  the records state, so "are we making money" is answered in CAD and USD at a stated rate;
* **the recommendation** among the options and why, and every assumption;
* **history**: each change the person asked for, what moved and the margin before and after;
* **document**: what the customer's quotation prints besides the items, read from their
  records when the draft is made (``operating.quote_document``: letterhead, Sold To / Ship
  To, customer number, salesperson, terms, and the surcharge and tax lines their Sage
  invoices apply).

Cost of one unit of an option (an "each", the unit FileMaker builds; ``each_per_unit`` turns
it into the item's selling unit by Sage's own unit conversions):

* a packaging or raw-material line: quantity per each x the component's price, from the
  newest priced purchase order line of that item (or the basis the person chose: a supplier,
  a period's weighted average, one PO, their own figure), else the price FileMaker carried on
  the manufacturing order (said so), else unknown;
* the fill (bulk plus what FileMaker's standard cost holds besides packaging): FileMaker's
  standard cost of the product as last made less the packaging on that order at the order's
  own prices, per kg of bulk, times the option's kg per each. Without a standard cost the
  Sage booked cost per each is used instead (said so). A fill that cannot be stated leaves
  the option's cost unknown;
* an option whose cost has an unknown line has NO cost and NO margin: never a 0 in its place.

Money is ``Decimal`` throughout; a draft stores amounts as strings. Nothing here reads a
store or writes anywhere: ``operating.quote_evidence`` reads, ``operator_api.quote_api``
keeps drafts and prepares the finish (document, email, record) for the person's confirm.

Evidence label: ``isolated-fixture`` (``operating/tests/test_quote_draft.py``).
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Optional, Sequence

from operating.landed_cost_portal import RATE_DEFAULTS as _PORTAL_RATES

SCHEMA = "plx-quote-draft/v1"
CENT = Decimal("0.01")
RATE_PLACES = Decimal("0.0001")
UNIT_PLACES = Decimal("0.0001")
PCT = Decimal("0.1")
HUNDRED = Decimal(100)
# the Portal's own quoting default (``landed_cost_portal.RATE_DEFAULTS["marginPct"]``), used
# while the Portal's RateSettings are not captured; the draft says so
DEFAULT_MARGIN_PCT = Decimal(str(_PORTAL_RATES["marginPct"]))
MARGIN_BASIS = ("the Portal's default quoting margin (its RateSettings are not captured, "
                "so the Portal's built-in default applies)")
CURRENCIES = ("CAD", "USD")
OPS = ("select_option", "drop_option", "add_option", "swap_component", "reprice_component",
       "add_cost", "remove_cost", "set_tiers", "set_margin", "set_price", "clear_price",
       "set_fx", "set_currency", "note")
PRICE_BASES = ("filemaker_order", "latest_po", "supplier", "period", "po", "person")


class QuoteRefused(ValueError):
    """A request or change the draft cannot take; ``code`` and the plain words say why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


# --------------------------------------------------------------------------- numbers

def dec(value: Any) -> Optional[Decimal]:
    """A Decimal from a database number or a numeric string; None for empty or unreadable.
    A float is read through its shortest repr (a JSON number the store handed back)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        got = Decimal(repr(value) if isinstance(value, float) else str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return got if got.is_finite() else None


def money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(value.quantize(CENT, ROUND_HALF_UP))


def unit_money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(value.quantize(UNIT_PLACES, ROUND_HALF_UP))


def line_money(value: Optional[Decimal]) -> Optional[str]:
    """A cost per each kept to 6 places (summed and multiplied by the units in a case before
    any rounding a person sees)."""
    return None if value is None else str(value.quantize(Decimal("0.000001"), ROUND_HALF_UP))


def qty_text(value: Decimal) -> str:
    """A quantity as plain digits (never 1E+2)."""
    return format(value.normalize(), "f")


def pct(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(value.quantize(PCT, ROUND_HALF_UP))


def _s(value: Any) -> str:
    return " ".join(str(value or "").split())


# --------------------------------------------------------------------------- prices

def po_unit_price(line: Mapping[str, Any]) -> tuple[Optional[Decimal], Optional[str], str]:
    """(price per ordered unit, currency, basis) of one purchase order line. The line total
    over the ordered quantity is the price paid per unit; when the stated unit price
    disagrees with it (a unit price that is the line's total, seen on Portal POs), the
    total's quotient is used and the basis says so. A line with no positive price states
    none (never a price of 0)."""
    qty, unit, total = dec(line.get("ordered_quantity")), dec(line.get("unit_price")), \
        dec(line.get("line_total"))
    cur = _s(line.get("line_total_currency") or line.get("unit_price_currency")).upper() or None
    if qty is not None and qty > 0 and total is not None and total > 0:
        per = total / qty
        if unit is not None and unit > 0 and abs(unit - per) > max(per * Decimal("0.01"),
                                                                   Decimal("0.0001")):
            return per, cur, "line total / quantity (the stated unit price disagrees)"
        return per, cur, "line total / quantity"
    if unit is not None and unit > 0:
        return unit, _s(line.get("unit_price_currency")).upper() or cur, "stated unit price"
    return None, cur, "no price on the line"


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()[:10]
    text = _s(value)
    return text[:10] or None


def price_evidence(lines: Sequence[Mapping[str, Any]], item_code: str, basis: str = "latest_po",
                   *, supplier: str = "", start: str = "", end: str = "", po: str = ""
                   ) -> dict[str, Any]:
    """The price of ``item_code`` on ``basis`` from its purchase order lines (newest first):
    ``{"price", "currency", "basis", "label", "sources": [...], "why"}``; ``price`` None
    with ``why`` when no line states one. ``period`` is the quantity-weighted average of the
    priced lines ordered in [start, end] (every one listed)."""
    mine = [ln for ln in lines if _s(ln.get("item_code")) == item_code]
    priced = []
    for ln in mine:
        price, cur, how = po_unit_price(ln)
        if price is not None and cur:
            priced.append((ln, price, cur, how))
    def src(ln: Mapping[str, Any], price: Decimal, cur: str, how: str) -> dict[str, Any]:
        return {"kind": "purchase_order_line", "ref": _s(ln.get("po_number")),
                "supplier": _s(ln.get("supplier")), "date": _iso(ln.get("order_date")),
                "price": unit_money(price), "currency": cur, "how": how,
                "quantity": str(dec(ln.get("ordered_quantity")) or ""),
                "handle": ln.get("handle")}
    if basis == "latest_po":
        if not priced:
            return {"price": None, "why": f"no priced purchase order line of {item_code}"
                    + (f" ({len(mine)} without a price)" if mine else "")}
        ln, price, cur, how = priced[0]
        return {"price": price, "currency": cur, "basis": "latest_po",
                "label": f"newest PO {_s(ln.get('po_number'))} ({_s(ln.get('supplier'))}, "
                         f"{_iso(ln.get('order_date')) or 'undated'})",
                "sources": [src(ln, price, cur, how)]}
    if basis == "supplier":
        want = _s(supplier).lower()
        hit = [p for p in priced if want and want in _s(p[0].get("supplier")).lower()]
        if not hit:
            return {"price": None, "why": f"no priced PO line of {item_code} from a supplier "
                                          f"named like \"{supplier}\""}
        ln, price, cur, how = hit[0]
        return {"price": price, "currency": cur, "basis": "supplier",
                "label": f"newest PO from {_s(ln.get('supplier'))}: {_s(ln.get('po_number'))} "
                         f"({_iso(ln.get('order_date')) or 'undated'})",
                "sources": [src(ln, price, cur, how)]}
    if basis == "po":
        hit = [p for p in priced if _s(p[0].get("po_number")).upper() == _s(po).upper()]
        if not hit:
            return {"price": None, "why": f"PO {po} has no priced line of {item_code}"}
        ln, price, cur, how = hit[0]
        return {"price": price, "currency": cur, "basis": "po",
                "label": f"PO {_s(ln.get('po_number'))} ({_s(ln.get('supplier'))}, "
                         f"{_iso(ln.get('order_date')) or 'undated'})",
                "sources": [src(ln, price, cur, how)]}
    if basis == "period":
        lo, hi = _iso(start), _iso(end)
        if not lo or not hi or lo > hi:
            raise QuoteRefused("bad_period", "A period needs a start and an end date "
                                             "(YYYY-MM-DD), the start first.")
        inside = [p for p in priced if _iso(p[0].get("order_date"))
                  and lo <= _iso(p[0].get("order_date")) <= hi]
        currencies = {p[2] for p in inside}
        if not inside:
            return {"price": None, "why": f"no priced PO line of {item_code} ordered "
                                          f"{lo} to {hi}"}
        if len(currencies) > 1:
            return {"price": None, "why": f"PO lines of {item_code} in {lo} to {hi} are in "
                                          f"{' and '.join(sorted(currencies))}: no one average"}
        qty = sum((dec(p[0].get("ordered_quantity")) or Decimal(0)) for p in inside)
        if qty <= 0:
            return {"price": None, "why": f"PO lines of {item_code} in {lo} to {hi} state no "
                                          "quantity to weigh by"}
        weighted = sum(p[1] * (dec(p[0].get("ordered_quantity")) or Decimal(0))
                       for p in inside) / qty
        return {"price": weighted, "currency": inside[0][2], "basis": "period",
                "label": f"quantity-weighted average of {len(inside)} PO line(s) ordered "
                         f"{lo} to {hi}",
                "sources": [src(*p) for p in inside]}
    raise QuoteRefused("bad_basis", f"A price basis is one of {', '.join(PRICE_BASES)}.")


def supplier_choices(lines: Sequence[Mapping[str, Any]], item_code: str) -> list[dict[str, Any]]:
    """The newest priced PO line of ``item_code`` from each supplier that sold it: what the
    person can switch to."""
    seen: dict[str, dict[str, Any]] = {}
    for ln in lines:
        if _s(ln.get("item_code")) != item_code:
            continue
        price, cur, how = po_unit_price(ln)
        name = _s(ln.get("supplier"))
        if price is None or not name or name.lower() in seen:
            continue
        seen[name.lower()] = {"supplier": name, "price": unit_money(price), "currency": cur,
                              "po": _s(ln.get("po_number")), "date": _iso(ln.get("order_date")),
                              "handle": ln.get("handle")}
    return list(seen.values())


# --------------------------------------------------------------------------- units

def _entered_as(exact: Decimal, stored: Decimal) -> bool:
    """Whether ``stored`` is ``exact`` as someone entered it: rounded or cut at the decimals
    ``stored`` itself has (1/6 entered as 0.16666 or 0.16667)."""
    places = max(0, -stored.normalize().as_tuple().exponent)
    step = Decimal(1).scaleb(-places)
    return stored.normalize() in {exact.quantize(step, ROUND_DOWN).normalize(),
                                  exact.quantize(step, ROUND_HALF_UP).normalize()}


def each_per_unit(units: Sequence[Mapping[str, Any]], selling_unit: str,
                  box: Any = None) -> tuple[Optional[Decimal], str]:
    """How many eaches one selling unit holds: Sage's units of the item (each unit's
    conversion to the stocking unit), conversion(selling) / conversion(EA). Sage keeps a
    conversion to 6 decimals (1/6 EA is 0.166660): when FileMaker's units per box
    (``box``) gives Sage's stored figure at those 6 decimals, the box's whole number is the
    exact one. Sage stating no EA conversion: FileMaker's units per box, said so."""
    conv = {(_s(u.get("unit")).upper()): dec(u.get("conversion")) for u in units}
    sell = _s(selling_unit).upper()
    per_box = dec(box)
    if not sell:
        return None, "the item's selling unit is not stated"
    if sell == "EA":
        return Decimal(1), "sold by the each"
    a, b = conv.get(sell), conv.get("EA")
    if a is None or b is None or b <= 0:
        if per_box is not None and per_box > 0:
            return per_box, (f"Sage states no {sell} to EA conversion for this item; "
                             f"FileMaker's units per box: {qty_text(per_box)}")
        return None, f"Sage states no conversion between {sell} and EA for this item"
    if per_box is not None and per_box > 0 and a > 0 and _entered_as(a / per_box, b):
        return per_box, (f"Sage units: 1 {sell} = {qty_text(a)}, 1 EA = {qty_text(b)} (1/"
                         f"{qty_text(per_box)} as entered), FileMaker's {qty_text(per_box)} "
                         "per box")
    return a / b, f"Sage units: 1 {sell} = {qty_text((a / b).quantize(UNIT_PLACES))} EA"


# --------------------------------------------------------------------------- building

def _new_id(seed: Mapping[str, Any]) -> str:
    raw = json.dumps(seed, sort_keys=True, default=str) + dt.datetime.now(
        dt.timezone.utc).isoformat()
    return "qd_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def _component_line(comp: Mapping[str, Any], po_lines: Sequence[Mapping[str, Any]],
                    fx: Optional[Mapping[str, Any]], *, basis: Optional[Mapping[str, Any]] = None
                    ) -> dict[str, Any]:
    """One packaging or raw-material line of an option, priced on ``basis``.

    The default is the price per each FileMaker carried on the manufacturing order: measured
    12-02 on the 85 packaging components of October-November orders with a PO, the newest
    PO's price per ordered unit agreed with the order's per-each price within 5% for 35 only;
    21 were more than ten times it (a PO line counted in cases, pallets or thousands while
    its unit says "ea"). So a PO price is used only when the person chooses it (newest PO, a
    supplier, a period, one PO), and the newest PO is always shown beside the order's price
    with how far apart they are, never silently swapped in. An item with no order price (a
    component swapped in) is priced from its newest PO, said so."""
    code = _s(comp.get("item_code"))
    qty = dec(comp.get("qty_per_unit"))
    line: dict[str, Any] = {"key": code, "role": comp.get("role") or "packaging",
                            "item_code": code, "name": _s(comp.get("name")),
                            "qty_per_each": str(qty) if qty is not None else None,
                            "item_handle": comp.get("item_handle"),
                            "bom_handle": comp.get("line_handle"),
                            "choices": supplier_choices(po_lines, code)}
    # FileMaker's price per each: the newest manufacturing order that used the item with a
    # price (any product), else this product's order
    current = comp.get("current") or {}
    own = dec(comp.get("order_price"))
    zero = own is not None and own == 0
    if zero:
        # this product's own order carries 0: the customer supplies it, or it was never
        # costed. Used as 0 and said, never replaced by another product's price
        carried, order_ref, order_date, order_line = (own, comp.get("order_ref"),
                                                      comp.get("order_date"),
                                                      comp.get("line_handle"))
        line["zero_price"] = ("FileMaker carries 0 for this component on order "
                              f"{comp.get('order_ref') or '?'}: the customer supplies it, or "
                              "it was never costed; confirm, or reprice it"
                              + (f" (another order carried {current['price']} on "
                                 f"{current.get('date')}, {current.get('order')})"
                                 if dec(current.get("price")) else ""))
    elif dec(current.get("price")) is not None and dec(current["price"]) > 0:
        carried, order_ref, order_date, order_line = (dec(current["price"]), current.get("order"),
                                                      current.get("date"),
                                                      current.get("line_handle"))
    elif own is not None and own > 0:
        carried, order_ref, order_date, order_line = (own, comp.get("order_ref"),
                                                      comp.get("order_date"),
                                                      comp.get("line_handle"))
    else:
        carried = order_ref = order_date = order_line = None
    line["order_price"] = unit_money(carried) if carried is not None else None
    line["order_ref"], line["order_date"] = order_ref, order_date
    line["order_line_handle"] = order_line
    newest = price_evidence(po_lines, code, "latest_po")
    b = dict(basis or {"basis": "filemaker_order"})
    if b.get("basis") == "person":
        price, cur = dec(b.get("price")), _s(b.get("currency")).upper()
        if price is None or price < 0 or cur not in CURRENCIES:
            raise QuoteRefused("bad_price", "A price you give needs an amount and CAD or USD.")
        ev = {"price": price, "currency": cur, "basis": "person",
              "label": "the price you gave" + (f" ({_s(b.get('why'))[:200]})"
                                               if b.get("why") else ""),
              "sources": [{"kind": "person", "why": _s(b.get("why"))[:200] or None}]}
    elif b.get("basis") == "filemaker_order":
        if carried is None and comp.get("line_withheld"):
            ev = {"price": None, "why": f"the price of {code} is withheld from you by its "
                                        "marking"}
        elif carried is None:
            po = newest.get("sources", [{}])[0] if newest.get("price") is not None else None
            ev = {"price": None, "why": f"no manufacturing order carries a price for {code}"
                  + (f"; the newest PO ({po['ref']}, {po['supplier']}, {po['date']}) states "
                     f"{po['price']} {po['currency']} per ordered unit, which may not be an "
                     "each: reprice it from that PO or give the price" if po else
                     "; no PO states one either: give the price")}
        else:
            ev = {"price": carried, "currency": "CAD", "basis": "filemaker_order",
                  "label": f"price per each FileMaker carried on order {order_ref or '?'}"
                           f" ({order_date or 'undated'})",
                  "sources": [{"kind": "manufacturing_order_line", "ref": order_ref,
                               "date": order_date, "handle": order_line,
                               "price": unit_money(carried), "currency": "CAD"}]}
    else:
        ev = price_evidence(po_lines, code, b.get("basis", "latest_po"),
                            supplier=b.get("supplier", ""), start=b.get("from", ""),
                            end=b.get("to", ""), po=b.get("po", ""))
        if ev.get("price") is not None:
            ev["label"] += " (its price per ordered unit, taken as per each)"
    line["basis"] = {k: v for k, v in b.items() if k in ("basis", "supplier", "from", "to", "po")}
    if newest.get("price") is not None:
        src = newest["sources"][0]
        line["newest_po"] = dict(src)
        if carried is not None and carried > 0 and newest.get("currency") == "CAD":
            line["newest_po"]["vs_order_pct"] = pct((newest["price"] - carried) / carried
                                                    * HUNDRED)
    if ev.get("price") is None:
        line.update(unit_price=None, currency=None, cost_cad_per_each=None,
                    price_label=None, sources=[], gap=ev.get("why") or "no price")
        return line
    price, cur = ev["price"], ev["currency"]
    cad = to_cad(price, cur, fx)
    line.update(unit_price=unit_money(price), currency=cur, price_label=ev["label"],
                sources=ev.get("sources") or [],
                cost_cad_per_each=line_money(cad * qty) if cad is not None and qty is not None
                else None,
                gap=None if cad is not None and qty is not None else
                ("no quantity per unit on the order" if qty is None else
                 f"a {cur} price needs an exchange rate"))
    return line


def to_cad(amount: Optional[Decimal], currency: Optional[str],
           fx: Optional[Mapping[str, Any]]) -> Optional[Decimal]:
    if amount is None or not currency:
        return None
    if currency == "CAD":
        return amount
    if currency == "USD" and fx and dec(fx.get("rate")):
        return amount * dec(fx["rate"])
    return None


def _fill_basis(product: Mapping[str, Any], bom: Mapping[str, Any],
                booked_each: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The fill cost per kg of bulk (or per each when the bulk's kg per each is unknown):
    FileMaker's standard cost of the product as last made less that order's packaging at
    the order's own prices; without a standard cost, the Sage booked cost per each."""
    lines = bom.get("lines") or []
    bulk = [ln for ln in lines if ln.get("role") == "fill"]
    others = [ln for ln in lines if ln.get("role") != "fill"]
    kg = dec(bulk[0].get("qty_per_unit")) if len(bulk) == 1 else None
    pack_at_order = Decimal(0)
    unpriced = []
    for ln in others:
        q, p = dec(ln.get("qty_per_unit")), dec(ln.get("order_price"))
        if q is None or p is None:
            unpriced.append(_s(ln.get("item_code")))
            continue
        pack_at_order += q * p
    std = dec(product.get("standard_cost"))
    order_no = _s((bom.get("order") or {}).get("order_number"))
    if std is not None and std > 0 and not unpriced:
        total, source = std, {"kind": "filemaker_standard_cost", "handle": product.get("handle"),
                              "value": unit_money(std),
                              "label": f"FileMaker standard cost of {product.get('fm_code')}"}
    elif booked_each is not None and not unpriced:
        total, source = booked_each["cost"], booked_each["source"]
    elif product.get("withheld") or any(ln.get("line_withheld") for ln in lines):
        return {"per_kg": None, "per_each": None,
                "gap": "fill cost unknown: the standard cost or the order's prices are withheld "
                       "from you by their marking"}
    else:
        why = ("the components " + ", ".join(unpriced) + " carry no price on order " + order_no
               if unpriced else "no FileMaker standard cost and no Sage booked cost")
        return {"per_kg": None, "per_each": None, "gap": f"fill cost unknown: {why}"}
    fill_each = total - pack_at_order
    if fill_each <= 0:
        return {"per_kg": None, "per_each": None,
                "gap": f"fill cost unknown: {source.get('label')} ({unit_money(total)}) does not "
                       f"cover order {order_no}'s packaging ({unit_money(pack_at_order)})"}
    out = {"per_each": fill_each, "kg_per_each": kg, "source": source,
           "packaging_at_order": unit_money(pack_at_order), "order": order_no,
           "label": f"{source.get('label')} {unit_money(total)} less packaging on order "
                    f"{order_no} at its own prices {unit_money(pack_at_order)}"}
    out["per_kg"] = fill_each / kg if kg is not None and kg > 0 else None
    return out


def build_option(oid: str, label: str, product: Mapping[str, Any], bom: Mapping[str, Any],
                 po_lines: Sequence[Mapping[str, Any]], fill: Mapping[str, Any],
                 fx: Optional[Mapping[str, Any]], *, each_per: Optional[Decimal],
                 each_basis: str, selling_unit: str, same_product: bool) -> dict[str, Any]:
    """One option: the product's components as its newest order made it, each priced."""
    lines: list[dict[str, Any]] = []
    gaps: list[str] = []
    bulk = [ln for ln in bom.get("lines") or [] if ln.get("role") == "fill"]
    order = bom.get("order") or {}
    for comp in bom.get("lines") or []:
        if comp.get("role") == "fill":
            continue
        comp = dict(comp, order_ref=order.get("order_number"),
                    order_date=_iso(order.get("realized_date") or order.get("scheduled_date")))
        line = _component_line(comp, po_lines, fx)
        lines.append(line)
        if line.get("gap"):
            gaps.append(f"{line['item_code']}: {line['gap']}")
    fill_line: dict[str, Any] = {"key": "fill", "role": "fill",
                                 "item_code": _s(bulk[0].get("item_code")) if bulk else "",
                                 "name": _s(bulk[0].get("name")) if bulk else "fill",
                                 "qty_per_each": _s(bulk[0].get("qty_per_unit")) if bulk else None,
                                 "bom_handle": bulk[0].get("line_handle") if bulk else None}
    kg = dec(bulk[0].get("qty_per_unit")) if len(bulk) == 1 else None
    if fill.get("gap"):
        fill_line.update(cost_cad_per_each=None, gap=fill["gap"], sources=[])
    elif same_product:
        fill_line.update(cost_cad_per_each=line_money(fill["per_each"]),
                         price_label=fill["label"], sources=[fill["source"]], gap=None)
    elif fill.get("per_kg") is not None and kg is not None:
        fill_line.update(cost_cad_per_each=line_money(fill["per_kg"] * kg),
                         price_label=f"{unit_money(fill['per_kg'])} per kg of bulk ("
                                     f"{fill['label']}) x {kg.normalize()} kg per each",
                         sources=[fill["source"]], gap=None)
    else:
        fill_line.update(cost_cad_per_each=None, sources=[],
                         gap="fill cost unknown: the bulk's kg per each is not on the order")
    lines.insert(0, fill_line)
    if fill_line.get("gap"):
        gaps.append(f"fill: {fill_line['gap']}")
    order = bom.get("order") or {}
    if not bom.get("lines"):
        gaps.append("no manufacturing order with components: what it is made of is unknown")
    return {"id": oid, "label": label,
            "product": {"item_code": _s(product.get("erp_code")), "fm_code": product.get("fm_code"),
                        "name": _s(product.get("name")), "handle": product.get("handle"),
                        "selling_unit": selling_unit,
                        "each_per_unit": qty_text(each_per) if each_per is not None
                        else None, "each_basis": each_basis},
            "bom": {"order": order.get("order_number"), "status": order.get("status"),
                    "date": _iso(order.get("realized_date") or order.get("scheduled_date")),
                    "handle": order.get("handle")},
            "lines": lines, "gaps": gaps}


def booked_cost_each(invoice_lines: Sequence[Mapping[str, Any]], each_per: Optional[Decimal]
                     ) -> Optional[dict[str, Any]]:
    """The Sage booked cost per each from the item's newest invoice line with a positive booked
    cost (cost / quantity in the selling unit / eaches per selling unit). A booked cost of 0
    states no cost (an item Sage did not cost): passed over, never read as free."""
    for ln in invoice_lines:
        cost, qty = dec(ln.get("cost")), dec(ln.get("quantity"))
        if cost is None or qty is None or qty <= 0 or cost <= 0:
            continue
        if _s(ln.get("cost_currency")).upper() != "CAD" or not each_per:
            continue
        per_unit = cost / qty
        return {"cost": per_unit / each_per, "per_selling_unit": unit_money(per_unit),
                "source": {"kind": "sage_booked_cost", "ref": _s(ln.get("invoice_number")),
                           "date": _iso(ln.get("invoice_date")), "handle": ln.get("handle"),
                           "label": f"Sage booked cost on {_s(ln.get('invoice_number'))}"}}
    return None


def choose_fx(rates: Sequence[Mapping[str, Any]], basis: str = "bc_rate_table",
              person_rate: Any = None, today: str = "") -> Optional[dict[str, Any]]:
    """The rate the draft prices at (CAD per USD) and its source."""
    if basis == "person":
        r = dec(person_rate)
        if r is None or r <= 0:
            raise QuoteRefused("bad_rate", "A rate you give is CAD per 1 USD, above 0.")
        return {"rate": str(r), "basis": "person", "label": "the rate you gave",
                "as_of": today or None, "handle": None}
    for r in rates:
        if r.get("basis") != basis:
            continue
        if basis == "bc_rate_table":
            a, rel = dec(r.get("amount")), dec(r.get("relational"))
            if a is None or rel is None or a <= 0 or rel <= 0:
                continue
            rate = rel / a
        else:
            rate = dec(r.get("rate"))
            if rate is None or rate <= 0:
                continue
        age = None
        if today and r.get("as_of"):
            try:
                age = (dt.date.fromisoformat(today[:10])
                       - dt.date.fromisoformat(_iso(r["as_of"]))).days
            except ValueError:
                age = None
        return {"rate": str(rate.quantize(RATE_PLACES, ROUND_HALF_UP)), "basis": basis,
                "label": r.get("label"), "as_of": _iso(r.get("as_of")), "age_days": age,
                "handle": r.get("handle")}
    return None


def recommend(draft: Mapping[str, Any], figures: Mapping[str, Any]) -> dict[str, Any]:
    """The option to quote and why: the lowest cost per kg of product among options whose
    every cost is stated (per selling unit when the kg is unknown and all share one unit);
    options with an unknown cost are named, never recommended over a known one."""
    known = [o for o in figures["options"] if o.get("unit_cost_cad") is not None]
    if not known:
        return {"option": None, "why": ["No option has every cost stated: see the gaps."]}
    if all(o.get("cost_cad_per_kg") for o in known):
        key, per = "cost_cad_per_kg", "kg of product"
    elif len({o["unit"] for o in known}) == 1:
        key, per = "unit_cost_cad", known[0]["unit"]
    else:
        return {"option": None, "why": ["The options are sold in different units and the "
                                        "amount of product in each is not stated, so they are "
                                        "not compared."]}
    best = min(known, key=lambda o: dec(o[key]))
    why = [f"Option {best['id']} costs CA${best[key]} per {per} "
           f"(CA${best['unit_cost_cad']} per {best['unit']}), the lowest of the options with "
           "every cost stated."]
    for o in known:
        if o is best:
            continue
        diff = dec(o[key]) - dec(best[key])
        why.append(f"Option {o['id']} ({o['label']}) costs CA${unit_money(diff)} more per {per} "
                   f"(CA${o['unit_cost_cad']} per {o['unit']}).")
    for o in figures["options"]:
        if o.get("unit_cost_cad") is None:
            why.append(f"Option {o['id']} ({o['label']}) has costs that are not stated, so it "
                       "is not compared: " + "; ".join(o.get("gaps") or []))
    at = best.get("at_last_price")
    if at and at.get("margin_pct") is not None:
        why.append(f"At the price this customer last paid ({at['price']} {at['currency']} on "
                   f"{at.get('invoice')}), option {best['id']} makes {at['margin_pct']}% margin"
                   + "".join(f"; {x['margin_pct']}% at {x['label']} ({x['rate']})"
                             for x in at.get("at_other_rates") or []
                             if x.get("margin_pct") is not None) + ".")
    src = next((o for o in draft["options"] if o["id"] == best["id"]), {"lines": []})
    for ln in src["lines"]:
        if ln.get("zero_price"):
            why.append(f"{ln['item_code']} ({ln['name']}): {ln['zero_price']}.")
    first = next((t for t in best["tiers"] if t.get("price")), None)
    if at and first and first.get("price_basis", "").endswith("target margin") \
            and at.get("currency") == figures.get("currency"):
        gap = (dec(first["price"]) - dec(at["price"])) / dec(at["price"]) * HUNDRED
        why.append(f"The target-margin price {first['price']} {at['currency']} is "
                   f"{pct(abs(gap))}% {'below' if gap < 0 else 'above'} the {at['price']} "
                   f"this customer last paid: quoting at their last price makes "
                   f"{at.get('margin_pct')}% margin (set_price to quote it).")
    watch = price_moves(draft, best["id"])
    return {"option": best["id"], "why": why, "price_moves": watch}


def price_moves(draft: Mapping[str, Any], oid: str) -> list[str]:
    """Each component of option ``oid`` priced from FileMaker whose newest PO, dated after the
    order that price comes from, states a different price: a cost that may have moved since.
    Said, not applied (a PO's unit is not checked against an each; the person reprices)."""
    opt = next((o for o in draft["options"] if o["id"] == oid), None)
    if not opt:
        return []
    out = []
    for ln in opt["lines"]:
        po = ln.get("newest_po") or {}
        made = ln.get("order_date") or ""
        if ln.get("basis", {}).get("basis") != "filemaker_order" or not po.get("date") \
                or po["date"] <= made or po.get("price") == ln.get("unit_price"):
            continue
        out.append(f"{ln['item_code']} ({ln['name']}): {po.get('supplier')} PO {po.get('ref')} "
                   f"on {po['date']} states {po.get('price')} {po.get('currency')} per ordered "
                   f"unit against {ln.get('unit_price')} per each on order "
                   f"{ln.get('order_ref')} ({made or 'undated'})"
                   + (f", {po['vs_order_pct']}%" if po.get("vs_order_pct") else "")
                   + ": reprice it from that PO if its unit is an each.")
    return out


def build(request: Mapping[str, Any], found: Mapping[str, Any], *, today: str,
          owner: str) -> dict[str, Any]:
    """A new draft from what ``quote_evidence`` found (``found``):
    customer, product (``fm``: the FileMaker product as chosen, ``units``), ``boms`` by FM code,
    ``variants`` (FM product rows to offer as options), ``po_lines``, ``invoice_lines`` (the
    item's), ``customer_lines`` (the customer's of the item), ``rates``."""
    customer = dict(found["customer"])
    product = dict(found["product"])
    fm = dict(found.get("fm") or {})
    currency = _s(request.get("currency") or customer.get("currency")).upper() or "CAD"
    if currency not in CURRENCIES:
        raise QuoteRefused("bad_currency", f"Quotes are in CAD or USD; {currency} is not.")
    fx = choose_fx(found.get("rates") or [], "bc_rate_table", today=today)
    selling = _s(request.get("unit") or (found.get("customer_lines") or [{}])[0].get(
        "quantity_unit") or (found.get("invoice_lines") or [{}])[0].get("quantity_unit")
        or product.get("uom")).upper()
    each_per, each_basis = each_per_unit(found.get("units") or [], selling,
                                         fm.get("units_per_box"))
    booked = booked_cost_each(found.get("invoice_lines") or [], each_per)
    draft: dict[str, Any] = {
        "schema": SCHEMA, "id": _new_id({"c": customer.get("handle"), "p": product.get("handle"),
                                         "o": owner}),
        "version": 1, "owner": owner, "created_at": today, "updated_at": today,
        "status": "draft",
        "request": {"text": _s(request.get("text"))[:2000], "origin": request.get("origin")},
        "customer": {k: customer.get(k) for k in ("name", "customer_code", "codes", "currency",
                                                  "email", "contact_person", "handle",
                                                  "source_systems")},
        "product": {"item_code": product.get("sage_item") or product.get("item_code"),
                    "listed_as": product.get("item_code"), "name": product.get("name"),
                    "handle": product.get("handle"), "selling_unit": selling},
        "quote_currency": currency, "fx": fx,
        "fx_other": [r for r in (choose_fx(found.get("rates") or [], b, today=today)
                                 for b in ("sage_posted",)) if r],
        "target_margin_pct": str(DEFAULT_MARGIN_PCT), "margin_basis": MARGIN_BASIS,
        "tiers": [], "prices": {}, "fixed_costs": [], "options": [], "selected": None,
        "assumptions": [], "history": [], "evidence": {}, "finish": None,
    }
    draft["price_like"] = price_like(found.get("price_like"), found.get("price_like_lines"),
                                     selling)
    qty = dec(request.get("quantity"))
    tiers = [dec(t) for t in request.get("tiers") or []] or ([qty] if qty is not None else [])
    if not tiers and draft["price_like"]:
        # no quantity asked: the order sizes the customer priced like was invoiced at
        tiers = [dec(q) for q in draft["price_like"]["quantities"]]
    draft["tiers"] = sorted({qty_text(t) for t in tiers if t is not None and t > 0},
                            key=Decimal)
    if not draft["tiers"]:
        raise QuoteRefused("no_quantity", "Say how many to quote (in the item's selling unit, "
                                          f"{selling or 'its unit'}), or the tiers"
                           + (f": {draft['price_like']['customer']['name']} has no invoice of "
                              f"this item in {selling or 'its unit'} you may read to take them "
                              "from." if found.get("price_like") else "."))
    po_lines = found.get("po_lines") or []
    variants = found.get("variants") or ([fm] if fm else [])
    letters = iter("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    base_bom = (found.get("boms") or {}).get(fm.get("fm_code"), {"lines": []}) if fm else \
        {"lines": []}
    fill = _fill_basis(fm, base_bom, booked) if fm else {
        "gap": "fill cost unknown: no FileMaker product is made as this item"}
    for v in variants:
        bom = (found.get("boms") or {}).get(v.get("fm_code"), {"lines": []})
        same = v.get("fm_code") == fm.get("fm_code")
        units_v = (found.get("variant_units") or {}).get(v.get("erp_code") or "", None)
        if same:
            ep, eb, sell_v = each_per, each_basis, selling
        elif units_v is not None:
            sell_v = _s((found.get("variant_selling") or {}).get(v.get("erp_code")) or selling)
            ep, eb = each_per_unit(units_v, sell_v, v.get("units_per_box"))
        else:
            ep, eb, sell_v = None, "this variant has no Sage item", ""
        label = _s(v.get("name")) + (" (as last made)" if same else "")
        draft["options"].append(build_option(next(letters), label, v, bom, po_lines, fill, fx,
                                             each_per=ep, each_basis=eb, selling_unit=sell_v,
                                             same_product=same))
    if not draft["options"]:
        raise QuoteRefused("no_option", "Nothing states what this product is made of or what it "
                                        "costs, so no option could be made.")
    draft["selected"] = draft["options"][0]["id"]
    base = draft["options"][0]
    kg = next((dec(ln.get("qty_per_each")) for ln in base["lines"] if ln.get("role") == "fill"),
              None)
    each = dec(base["product"].get("each_per_unit"))
    draft["product"]["kg_per_unit"] = unit_money(kg * each) if kg is not None and each else None
    last = (found.get("customer_lines") or [None])[0]
    draft["evidence"] = {
        "booked": ({"per_each": unit_money(booked["cost"]),
                    "per_selling_unit": booked["per_selling_unit"], **booked["source"]}
                   if booked else None),
        "last_price": ({"price": unit_money(dec(last.get("unit_price"))),
                        "currency": _s(last.get("unit_price_currency")).upper(),
                        "unit": _s(last.get("quantity_unit")).upper(),
                        "invoice": _s(last.get("invoice_number")),
                        "date": _iso(last.get("invoice_date")), "handle": last.get("handle"),
                        "quantity": str(dec(last.get("quantity")) or "")}
                       if last and dec(last.get("unit_price")) else None),
        "fill": {k: (unit_money(v) if isinstance(v, Decimal) else v)
                 for k, v in fill.items()},
        "fm_products": found.get("fm_all") or [],
    }
    if "documents" in found:
        # what the customer's document prints besides the items (operating.quote_document)
        from operating import quote_document as qdoc
        docs = found.get("documents") or {}
        draft["document"] = {
            "header": qdoc.header(docs, customer, found.get("letterhead") or [], currency),
            "charges": qdoc.charge_rule(docs, currency)}
    draft["assumptions"] = assumptions(draft)
    return draft


def price_like(customer: Optional[Mapping[str, Any]], lines: Optional[Sequence[Mapping[str, Any]]],
               selling: str) -> Optional[dict[str, Any]]:
    """The customer whose prices the quote follows (``price_like``) and its invoice lines of
    the item in the quote's selling unit with a price, newest first, each as its record says
    (quantity, unit, price, currency, invoice, date, handle); ``quantities``: the order sizes
    they were invoiced at. None when no customer is named. Lines in another unit are counted
    and left out (a case and an each are not one price)."""
    if not customer:
        return None
    kept, other_unit, withheld = [], 0, 0
    for ln in lines or ():
        if "unit_price" in (ln.get("withheld") or ()):
            withheld += 1   # the reader may not read it: said, never read as no invoice
            continue
        price, qty = dec(ln.get("unit_price")), dec(ln.get("quantity"))
        if price is None or price <= 0 or qty is None or qty <= 0:
            continue
        if _s(ln.get("quantity_unit")).upper() != selling:
            other_unit += 1
            continue
        kept.append({"quantity": qty_text(qty), "unit": selling, "price": unit_money(price),
                     "currency": _s(ln.get("unit_price_currency")).upper(),
                     "invoice": _s(ln.get("invoice_number")),
                     "date": _iso(ln.get("invoice_date")), "handle": ln.get("handle")})
    return {"customer": {k: customer.get(k) for k in ("name", "customer_code", "handle")},
            "lines": kept, "other_unit": other_unit, "withheld": withheld, "on": True,
            "quantities": sorted({ln["quantity"] for ln in kept}, key=Decimal)}


def like_price(draft: Mapping[str, Any], tier: str) -> Optional[dict[str, Any]]:
    """The price ``tier`` takes from the customer the quote follows: its invoice line with the
    largest quantity at or below the tier (the size it was priced at), the newest of those;
    in the quote's currency, converted at the draft's rate when invoiced in the other (said).
    None: no such line (the tier is priced at the target margin, said)."""
    like = draft.get("price_like") or {}
    if not like.get("on"):
        return None
    q = Decimal(tier)
    fit = [ln for ln in like.get("lines") or () if Decimal(ln["quantity"]) <= q]
    if not fit:
        return None
    top = max(Decimal(ln["quantity"]) for ln in fit)
    ln = next(x for x in fit if Decimal(x["quantity"]) == top)   # newest first
    cur, price = draft["quote_currency"], Decimal(ln["price"])
    said = (f"as {like['customer']['name']} was invoiced for {ln['quantity']} {ln['unit']} on "
            f"{ln['invoice']} ({ln['date']})")
    if ln["currency"] != cur:
        rate = dec((draft.get("fx") or {}).get("rate"))
        if ln["currency"] not in CURRENCIES or rate is None:
            return {"price": None, "basis": said, "status": f"{ln['currency']} price, no rate "
                                                            f"to {cur}"}
        price = (price * rate if cur == "CAD" else price / rate).quantize(CENT, ROUND_HALF_UP)
        said += f", {ln['price']} {ln['currency']} at {draft['fx']['rate']} CAD per USD"
    return {"price": price, "basis": said, "line": ln}


def assumptions(draft: Mapping[str, Any]) -> list[str]:
    out = [f"Target margin {draft['target_margin_pct']}%: {draft['margin_basis']}."]
    like = draft.get("price_like")
    if like:
        who = like["customer"]["name"]
        if not like.get("on"):
            out.append(f"Priced at the target margin, not as {who} is (you set the margin).")
        elif like["lines"]:
            out.append(f"Each tier is priced as {who} was invoiced for this item at the largest "
                       "order size at or below the tier (the newest such invoice); a tier below "
                       f"every size they were invoiced at is priced at the target margin. "
                       f"{who} was invoiced at: " + ", ".join(
                           f"{ln['quantity']} {ln['unit']} {ln['price']} {ln['currency']} "
                           f"({ln['invoice']}, {ln['date']})" for ln in like["lines"]) + ".")
        elif like.get("withheld"):
            out.append(f"{who}'s prices for this item are withheld from you "
                       f"({like['withheld']} invoice lines): every tier is priced at the "
                       "target margin.")
        else:
            out.append(f"{who} has no invoice of this item in "
                       f"{(draft.get('product') or {}).get('selling_unit') or 'its unit'}: "
                       "every tier is priced at the target margin.")
        if like.get("withheld") and like["lines"]:
            out.append(f"{like['withheld']} of {who}'s invoice lines of this item have their "
                       "price withheld from you and are not used.")
        if like.get("other_unit"):
            out.append(f"{like['other_unit']} of {who}'s invoice lines of this item are in "
                       "another unit and are not used.")
    fx = draft.get("fx")
    if fx:
        stale = f", {fx['age_days']} days old" if fx.get("age_days") else ""
        out.append(f"Exchange rate {fx['rate']} CAD per USD from {fx['label']} "
                   f"({fx.get('as_of') or 'undated'}{stale}).")
    else:
        out.append("No exchange rate is stated in the records: USD figures are not given.")
    for other in draft.get("fx_other") or []:
        out.append(f"{other['label']} is {other['rate']} CAD per USD ({other.get('as_of')}); "
                   "margins at that rate are shown beside.")
    ev = draft.get("evidence") or {}
    fill = ev.get("fill") or {}
    if fill.get("label"):
        out.append(f"Fill (bulk and what the standard cost holds besides packaging): "
                   f"{fill['label']}. The record does not say whether it includes labour "
                   "and overhead.")
    if len(ev.get("fm_products") or []) > 1:
        out.append("Several FileMaker products name this item: "
                   + ", ".join(p.get("fm_code") or "?" for p in ev["fm_products"])
                   + "; the one made most recently is used.")
    booked = ev.get("booked")
    if booked:
        item = (draft.get("product") or {}).get("item_code")
        built = next((o["unit_cost_cad"] for o in figures(draft)["options"]
                      if o.get("item_code") == item and o.get("unit_cost_cad")), None)
        apart = (f"; this draft's build-up is {built}, "
                 f"{pct((dec(built) - dec(booked['per_selling_unit'])) / dec(booked['per_selling_unit']) * HUNDRED)}"
                 "% from it" if built and dec(booked["per_selling_unit"]) else "")
        out.append(f"Cross-check: Sage booked {booked['per_selling_unit']} CAD per "
                   f"{(draft.get('product') or {}).get('selling_unit') or 'unit'} on "
                   f"{booked['ref']} ({booked['date']}){apart}.")
    for fc in draft.get("fixed_costs") or []:
        out.append(f"{fc['label']}: {fc['amount']} {fc['currency']} per order, "
                   + ("from " + fc["source"]["label"] if fc.get("source", {}).get("label")
                      else "your own figure") + ".")
    return out


# --------------------------------------------------------------------------- figures

def _fixed_cad(draft: Mapping[str, Any]) -> tuple[Optional[Decimal], list[str]]:
    total, gaps = Decimal(0), []
    for fc in draft.get("fixed_costs") or []:
        cad = to_cad(dec(fc.get("amount")), fc.get("currency"), draft.get("fx"))
        if cad is None:
            gaps.append(f"{fc['label']}: a {fc.get('currency')} amount needs an exchange rate")
            continue
        total += cad
    return (None if gaps else total), gaps


def figures(draft: Mapping[str, Any]) -> dict[str, Any]:
    """Every number the draft shows, computed now from what it holds: per option the unit cost
    (CAD per selling unit), per tier the price, revenue, cost and margin in CAD and USD at the
    draft's rate, and at the other stated rates; and at the customer's last price."""
    fx = draft.get("fx")
    rate = dec(fx.get("rate")) if fx else None
    cur = draft["quote_currency"]
    asked = dec(draft.get("target_margin_pct"))
    target = DEFAULT_MARGIN_PCT if asked is None else asked   # 0% is a real target, not "unset"
    fixed, fixed_gaps = _fixed_cad(draft)
    others = [(o, dec(o.get("rate"))) for o in draft.get("fx_other") or []]
    base_unit = (draft.get("product") or {}).get("selling_unit") or "unit"
    base_kg = dec((draft.get("product") or {}).get("kg_per_unit"))
    out_opts = []
    for opt in draft["options"]:
        each = dec(opt["product"].get("each_per_unit"))
        unit = opt["product"].get("selling_unit") or "unit"
        gaps = list(opt.get("gaps") or []) + fixed_gaps
        costs = [dec(ln.get("cost_cad_per_each")) for ln in opt["lines"]]
        unit_cost = None
        if each is not None and all(c is not None for c in costs) and not opt.get("gaps"):
            unit_cost = sum(costs, Decimal(0)) * each
        elif each is None:
            gaps.append(f"eaches per {unit} unknown: {opt['product'].get('each_basis')}")
        fill_kg = next((dec(ln.get("qty_per_each")) for ln in opt["lines"]
                        if ln.get("role") == "fill"), None)
        kg_unit = fill_kg * each if fill_kg is not None and each is not None else None
        o = {"id": opt["id"], "label": opt["label"], "unit": unit,
             "item_code": opt["product"].get("item_code"),
             "unit_cost_cad": unit_money(unit_cost), "gaps": gaps, "tiers": [],
             "kg_per_unit": unit_money(kg_unit),
             "cost_cad_per_kg": unit_money(unit_cost / kg_unit)
             if unit_cost is not None and kg_unit else None}
        for t in draft["tiers"]:
            qty = Decimal(t)
            row: dict[str, Any] = {"quantity": t}
            if kg_unit is not None and base_kg is not None and kg_unit != base_kg:
                # another size: the same amount of product as the tier of the quoted item
                qty = (Decimal(t) * base_kg / kg_unit).to_integral_value(ROUND_CEILING)
                row.update(units=qty_text(qty), equal_bulk_of=f"{t} {base_unit}")
            elif unit != base_unit:
                row["status"] = (f"not comparable: {unit} and {base_unit} hold an unknown "
                                 "amount of product")
                o["tiers"].append(row)
                continue
            if unit_cost is None or fixed is None:
                row["status"] = "cost unknown"
                o["tiers"].append(row)
                continue
            cost_unit = unit_cost + fixed / qty
            set_price = dec((draft.get("prices") or {}).get(t))
            liked = like_price(draft, t) if set_price is None and opt["product"].get(
                "item_code") == (draft.get("product") or {}).get("item_code") else None
            if set_price is not None:
                price, how = set_price, "your price"
            elif liked is not None and liked["price"] is not None:
                price, how = liked["price"], liked["basis"]
                row["source"] = {k: liked["line"][k] for k in ("invoice", "date", "handle")}
            else:
                if liked is not None:
                    row["price_like_status"] = liked["status"]
                price_cad = cost_unit / (1 - target / HUNDRED)
                if cur == "USD":
                    if rate is None:
                        row["status"] = "no exchange rate for a USD price"
                        o["tiers"].append(row)
                        continue
                    price = (price_cad / rate).quantize(CENT, ROUND_HALF_UP)
                else:
                    price = price_cad.quantize(CENT, ROUND_HALF_UP)
                how = f"{qty_text(target)}% target margin"
            row.update(_economics(price, cur, qty, cost_unit, rate))
            row.update(price=money(price), price_basis=how, unit_cost_cad=unit_money(cost_unit))
            row["at_other_rates"] = [dict(_economics(price, cur, qty, cost_unit, r),
                                          rate=str(r), label=oth["label"])
                                     for oth, r in others if r]
            o["tiers"].append(row)
        last = (draft.get("evidence") or {}).get("last_price")
        if last and unit_cost is not None and fixed is not None and \
                opt["product"].get("item_code") == (draft.get("product") or {}).get("item_code") \
                and last.get("unit") == unit and last.get("currency") in CURRENCIES:
            q0 = Decimal(draft["tiers"][0])
            lp = Decimal(last["price"])
            o["at_last_price"] = dict(_economics(lp, last["currency"], q0,
                                                 unit_cost + fixed / q0, rate),
                                      price=last["price"], currency=last["currency"],
                                      invoice=last.get("invoice"), quantity=draft["tiers"][0],
                                      at_other_rates=[dict(_economics(
                                          lp, last["currency"], q0, unit_cost + fixed / q0, r),
                                          rate=str(r), label=oth["label"])
                                          for oth, r in others if r])
        out_opts.append(o)
    got = {"currency": cur, "rate": fx.get("rate") if fx else None, "options": out_opts,
           "selected": draft.get("selected"), "fixed_cad_per_order": money(fixed)}
    got["recommendation"] = recommend(draft, got)
    return got


def _economics(price: Decimal, cur: str, qty: Decimal, cost_unit_cad: Decimal,
               rate: Optional[Decimal]) -> dict[str, Any]:
    """Revenue, cost and margin of ``qty`` at ``price`` (in ``cur``) against a CAD unit cost:
    CAD always, USD beside it when a rate is stated."""
    price_cad = price if cur == "CAD" else (price * rate if rate else None)
    if price_cad is None:
        return {"status": "no exchange rate"}
    revenue_cad = price_cad * qty
    cost_cad = cost_unit_cad * qty
    margin_cad = revenue_cad - cost_cad
    out = {"revenue_cad": money(revenue_cad), "cost_cad": money(cost_cad),
           "margin_cad": money(margin_cad),
           "margin_pct": pct(margin_cad / revenue_cad * HUNDRED) if revenue_cad > 0 else None,
           "making_money": margin_cad > 0}
    if rate:
        out.update(revenue_usd=money(revenue_cad / rate), cost_usd=money(cost_cad / rate),
                   margin_usd=money(margin_cad / rate))
    return out


def headline(draft: Mapping[str, Any], figs: Optional[Mapping[str, Any]] = None
             ) -> dict[str, Any]:
    """The selected option at the first tier: what "are we making money" reads."""
    figs = figs or figures(draft)
    opt = next((o for o in figs["options"] if o["id"] == draft.get("selected")), None)
    if not opt or not opt["tiers"]:
        return {"option": draft.get("selected"), "status": "no option"}
    t = opt["tiers"][0]
    return {"option": opt["id"], "quantity": t["quantity"], "unit": opt["unit"],
            **{k: t.get(k) for k in ("price", "margin_cad", "margin_usd", "margin_pct",
                                     "making_money", "status")}}


# --------------------------------------------------------------------------- changes

Lookup = Callable[[str, Mapping[str, Any]], Any]


def apply(draft: Mapping[str, Any], ops: Sequence[Mapping[str, Any]], *, today: str,
          by: str, lookup: Optional[Lookup] = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The draft after ``ops`` (each ``{"op": one of OPS, ...}``), and what changed: every
    field that moved (before, after) and the headline margin before and after. ``lookup``
    reads what a change needs from the records (``po_lines`` of an item, a cost's source,
    a variant's option); without it such a change is refused. An unknown op, or one the
    draft cannot take, refuses the whole set (nothing half-applied)."""
    if not isinstance(ops, (list, tuple)) or not ops:
        raise QuoteRefused("no_change", "Name at least one change.")
    if draft.get("status") != "draft":
        raise QuoteRefused("finished", "This quote is finished; start a new draft to change it.")
    new = copy.deepcopy(dict(draft))
    before_figs = figures(draft)
    said: list[str] = []
    for op in ops:
        if not isinstance(op, Mapping) or op.get("op") not in OPS:
            raise QuoteRefused("bad_op", "Each change is one of " + ", ".join(OPS) + ".")
        said.append(_apply_one(new, op, lookup, today))
    new["version"] = int(draft.get("version") or 1) + 1
    new["updated_at"] = today
    new["assumptions"] = assumptions(new)
    after_figs = figures(new)
    change = {"version": new["version"], "at": today, "by": by, "ops": [dict(o) for o in ops],
              "said": said, "moved": diff_figures(before_figs, after_figs),
              "before": headline(draft, before_figs), "after": headline(new, after_figs)}
    new["history"] = [*(draft.get("history") or []), change]
    return new, change


def _option(draft: Mapping[str, Any], oid: Any) -> dict[str, Any]:
    got = next((o for o in draft["options"] if o["id"] == _s(oid).upper()), None)
    if got is None:
        raise QuoteRefused("no_such_option", f"There is no option {oid}: the options are "
                           + ", ".join(o["id"] for o in draft["options"]) + ".")
    return got


def _need(lookup: Optional[Lookup], what: str, args: Mapping[str, Any]) -> Any:
    if lookup is None:
        raise QuoteRefused("needs_records", "This change reads the records; it can't be made "
                                            "here.")
    return lookup(what, args)


def _apply_one(d: dict[str, Any], op: Mapping[str, Any], lookup: Optional[Lookup],
               today: str) -> str:
    kind = op["op"]
    if kind == "select_option":
        o = _option(d, op.get("option"))
        d["selected"] = o["id"]
        return f"Quoting option {o['id']} ({o['label']})."
    if kind == "drop_option":
        o = _option(d, op.get("option"))
        if len(d["options"]) == 1:
            raise QuoteRefused("last_option", "That is the only option: add another first.")
        d["options"] = [x for x in d["options"] if x["id"] != o["id"]]
        if d["selected"] == o["id"]:
            d["selected"] = d["options"][0]["id"]
        return f"Dropped option {o['id']} ({o['label']})."
    if kind == "add_option":
        got = _need(lookup, "variant", op)
        oid = next(c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                   if c not in {o["id"] for o in d["options"]})
        got = dict(got, id=oid)
        d["options"].append(got)
        return f"Added option {oid} ({got['label']})."
    if kind == "swap_component":
        o = _option(d, op.get("option") or d["selected"])
        old, new_code = _s(op.get("component")), _s(op.get("item_code"))
        line = next((ln for ln in o["lines"] if ln["item_code"] == old and ln["role"] != "fill"),
                    None)
        if line is None:
            raise QuoteRefused("no_such_component", f"Option {o['id']} has no component {old}.")
        if not new_code:
            raise QuoteRefused("no_item", "Name the item to use instead (its code).")
        info = _need(lookup, "item", {"item_code": new_code}) or {}
        po = _need(lookup, "po_lines", {"item_codes": [new_code]})
        comp = {"item_code": new_code, "name": info.get("name") or new_code,
                "qty_per_unit": op.get("qty_per_each") or line["qty_per_each"],
                "role": line["role"], "item_handle": info.get("handle"),
                "current": info.get("current")}
        fresh = _component_line(comp, po, d.get("fx"))
        fresh["replaces"] = old
        o["lines"] = [fresh if ln is line else ln for ln in o["lines"]]
        o["gaps"] = [g for g in o["gaps"] if not g.startswith(f"{old}:")]
        if fresh.get("gap"):
            o["gaps"].append(f"{new_code}: {fresh['gap']}")
        return f"Option {o['id']}: {old} replaced by {new_code} ({fresh.get('name')})."
    if kind == "reprice_component":
        basis = _s(op.get("basis")) or "latest_po"
        if basis not in PRICE_BASES:
            raise QuoteRefused("bad_basis", f"A price basis is one of {', '.join(PRICE_BASES)}.")
        code = _s(op.get("component"))
        targets = [o for o in d["options"] if not op.get("option")
                   or o["id"] == _s(op.get("option")).upper()]
        hit = [(o, ln) for o in targets for ln in o["lines"]
               if ln["item_code"] == code and ln["role"] != "fill"]
        if not hit:
            raise QuoteRefused("no_such_component", f"No option has a component {code}.")
        po = _need(lookup, "po_lines", {"item_codes": [code]}) \
            if basis not in ("person", "filemaker_order") else []
        b = {"basis": basis, **{k: _s(op.get(k)) for k in ("supplier", "from", "to", "po", "why")
                                if op.get(k)}}
        if basis == "person":
            b.update(price=op.get("price"), currency=_s(op.get("currency")).upper())
        for o, ln in hit:
            comp = {"item_code": code, "name": ln["name"], "qty_per_unit": ln["qty_per_each"],
                    "role": ln["role"], "item_handle": ln.get("item_handle"),
                    "line_handle": ln.get("bom_handle"),
                    "current": {"price": ln.get("order_price"), "order": ln.get("order_ref"),
                                "date": ln.get("order_date"),
                                "line_handle": ln.get("order_line_handle")}}
            fresh = _component_line(comp, po, d.get("fx"), basis=b)
            if fresh.get("gap"):
                raise QuoteRefused("no_price", f"{code}: {fresh['gap']}")
            o["lines"] = [fresh if x is ln else x for x in o["lines"]]
            o["gaps"] = [g for g in o["gaps"] if not g.startswith(f"{code}:")]
        label = next(x for x in hit[0][0]["lines"] if x["item_code"] == code)["price_label"]
        return f"{code} now priced on the {label}."
    if kind == "add_cost":
        label = _s(op.get("label"))[:120]
        if not label:
            raise QuoteRefused("no_label", "Say what the cost is (e.g. freight).")
        handle = _s(op.get("source"))
        if handle:
            src = _need(lookup, "cost_source", {"handle": handle})
            if not src:
                raise QuoteRefused("no_source", "That record is not one a cost can come from, or "
                                                "you may not read it.")
            amount, cur = dec(src.get("amount")), _s(src.get("currency")).upper()
            if amount is None or amount <= 0 or cur not in CURRENCIES:
                raise QuoteRefused("no_amount", f"{src.get('label')} states no amount in CAD or "
                                                "USD.")
            source = {"kind": src.get("view"), "label": _s(src.get("label")), "handle": handle}
        else:
            amount, cur = dec(op.get("amount")), _s(op.get("currency")).upper()
            if amount is None or amount <= 0 or cur not in CURRENCIES:
                raise QuoteRefused("bad_amount", "A cost needs an amount above 0 and CAD or USD "
                                                 "(or a record it comes from).")
            source = {"kind": "person"}
        key = "cost_" + hashlib.sha256(f"{label}|{handle}|{amount}".encode()).hexdigest()[:8]
        d["fixed_costs"] = [*(d.get("fixed_costs") or []),
                            {"key": key, "label": label, "amount": money(amount),
                             "currency": cur, "source": source}]
        return f"Added {label}: {money(amount)} {cur} per order" + \
            (f" from {source['label']}." if source.get("label") else " (your figure).")
    if kind == "remove_cost":
        key = _s(op.get("key"))
        keep = [c for c in d.get("fixed_costs") or [] if c["key"] != key and c["label"] != key]
        if len(keep) == len(d.get("fixed_costs") or []):
            raise QuoteRefused("no_such_cost", f"There is no cost {key}.")
        d["fixed_costs"] = keep
        return f"Removed {key}."
    if kind == "set_tiers":
        qs = [dec(x) for x in op.get("quantities") or []]
        if not qs or any(q is None or q <= 0 for q in qs):
            raise QuoteRefused("bad_tiers", "Tiers are order quantities above 0.")
        d["tiers"] = sorted({qty_text(q) for q in qs}, key=Decimal)
        d["prices"] = {k: v for k, v in (d.get("prices") or {}).items() if k in d["tiers"]}
        return "Tiers: " + ", ".join(d["tiers"]) + "."
    if kind == "set_margin":
        m = dec(op.get("pct"))
        if m is None or m < 0 or m >= 100:
            raise QuoteRefused("bad_margin", "A target margin is a percent from 0 to below 100.")
        d["target_margin_pct"] = qty_text(m)
        d["margin_basis"] = "the margin you set"
        if d.get("price_like"):
            d["price_like"] = {**d["price_like"], "on": False}
        return f"Target margin {qty_text(m)}%."
    if kind == "set_price":
        p = dec(op.get("price"))
        if p is None or p <= 0:
            raise QuoteRefused("bad_price", f"A price is an amount in {d['quote_currency']} "
                                            "above 0.")
        tiers = [_s(op.get("quantity"))] if op.get("quantity") is not None else d["tiers"]
        tiers = [qty_text(dec(t)) for t in tiers if dec(t) is not None]
        if any(t not in d["tiers"] for t in tiers):
            raise QuoteRefused("no_such_tier", "That quantity is not a tier: set the tiers first.")
        for t in tiers:
            d.setdefault("prices", {})[t] = money(p)
        return f"Price {money(p)} {d['quote_currency']} for " + ", ".join(tiers) + "."
    if kind == "clear_price":
        d["prices"] = {}
        like = d.get("price_like") or {}
        return ("Prices back to " + (f"{like['customer']['name']}'s invoiced prices where they "
                                     "have one, else the target margin."
                                     if like.get("on") else "the target margin."))
    if kind == "set_fx":
        basis = _s(op.get("basis"))
        rates = _need(lookup, "rates", {}) if basis != "person" else []
        got = choose_fx(rates, basis, op.get("rate"), today)
        if got is None:
            raise QuoteRefused("no_rate", f"No {basis} rate is stated in the records.")
        old = d.get("fx")
        d["fx"] = got
        d["fx_other"] = [r for r in [old, *(d.get("fx_other") or [])]
                         if r and r.get("basis") != got["basis"]]
        _reprice_usd_lines(d)
        return f"Exchange rate {got['rate']} CAD per USD ({got['label']})."
    if kind == "set_currency":
        c = _s(op.get("currency")).upper()
        if c not in CURRENCIES:
            raise QuoteRefused("bad_currency", "Quotes are in CAD or USD.")
        if c != d["quote_currency"]:
            d["prices"] = {}
        d["quote_currency"] = c
        return f"Quoting in {c}."
    if kind == "note":
        text = _s(op.get("text"))[:400]
        if not text:
            raise QuoteRefused("no_text", "A note needs its words.")
        d.setdefault("notes", []).append(text)
        return f"Noted: {text}"
    raise QuoteRefused("bad_op", f"Unknown change {kind}.")   # pragma: no cover


def _reprice_usd_lines(d: dict[str, Any]) -> None:
    """A component priced in USD follows the draft's rate."""
    for o in d["options"]:
        for ln in o["lines"]:
            if ln.get("currency") == "USD" and ln.get("unit_price") and ln.get("qty_per_each"):
                cad = to_cad(dec(ln["unit_price"]), "USD", d.get("fx"))
                ln["cost_cad_per_each"] = line_money(cad * dec(ln["qty_per_each"]))


def diff_figures(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What moved between two figure sets: each option's unit cost, each tier's price and
    margin, the selection and the recommendation."""
    out: list[dict[str, Any]] = []
    b_opts = {o["id"]: o for o in before["options"]}
    a_opts = {o["id"]: o for o in after["options"]}
    for oid in sorted(set(b_opts) | set(a_opts)):
        b, a = b_opts.get(oid), a_opts.get(oid)
        if b is None or a is None:
            out.append({"what": f"option {oid}", "before": b and b["label"],
                        "after": a and a["label"]})
            continue
        if b["unit_cost_cad"] != a["unit_cost_cad"]:
            out.append({"what": f"option {oid} cost CAD per {a['unit']}",
                        "before": b["unit_cost_cad"], "after": a["unit_cost_cad"]})
        bt = {t["quantity"]: t for t in b["tiers"]}
        for t in a["tiers"]:
            p = bt.get(t["quantity"], {})
            for k in ("price", "margin_cad", "margin_usd", "margin_pct"):
                if p.get(k) != t.get(k):
                    out.append({"what": f"option {oid} at {t['quantity']}: {k}",
                                "before": p.get(k), "after": t.get(k)})
    for k in ("selected", "rate", "currency"):
        if before.get(k) != after.get(k):
            out.append({"what": k, "before": before.get(k), "after": after.get(k)})
    if before["recommendation"].get("option") != after["recommendation"].get("option"):
        out.append({"what": "recommended option", "before": before["recommendation"]["option"],
                    "after": after["recommendation"]["option"]})
    return out


__all__ = ["CURRENCIES", "DEFAULT_MARGIN_PCT", "OPS", "PRICE_BASES", "QuoteRefused", "SCHEMA",
           "apply", "booked_cost_each", "build", "build_option", "choose_fx", "dec",
           "diff_figures", "each_per_unit", "figures", "headline", "po_unit_price",
           "price_evidence", "recommend", "supplier_choices", "to_cad"]
