"""The lines of an order that its carrier copy does not hold (``purchase_order_lines``).

An order shows the lines of the ONE copy that holds them (``Purchase.carrier``), the other
copies' lines being the same lines again (a migration's twin of a line, read for its numbers:
``business_views_supply._line_numbers``). A copy that holds a line of a product the carrier
holds no line of is no twin of anything the carrier shows: that line is a real line of the
order, and a view that shows the carrier's alone leaves it out (a FileMaker order with more
items than the Portal's migrated copy; a BC posting with a line the Portal never had).

``add_uncarried_lines`` adds exactly those lines, and only when it is sure they are no twins:
every line of the carrier pairs with one of the copy's lines of the same product, so a
product the two copies name differently can never pass a twin off as a new line (that
order's extra lines stay out, never a line twice)."""
from __future__ import annotations

from typing import Any, Mapping


def add_uncarried_lines(model: Mapping[str, Any], lines: Mapping[str, Any],
                        for_item: Mapping[str, Any], pthings: Mapping[str, Any]) -> int:
    """Append to each order's ``lines`` the lines of its other copies the carrier has no line
    of the same product for, once per product (the first copy in record order holds it).
    A line's product is the one product thing its ``for_item`` links reach (``pthings``), none
    when it reaches none or several. Idempotent. Returns the number of lines added."""
    def product(ln: str) -> int | None:
        got = {id(pthings[p]) for p, _m in for_item.get(ln, ()) if p in pthings}
        return got.pop() if len(got) == 1 else None
    added = 0
    for po in model["orders"].values():
        if not po.lines or po.carrier is None or len(po.copy_lines) < 2:
            continue
        keyed = [product(ln) if ln in lines else None for ln, _m in po.lines]
        if any(key is None for key in keyed):
            continue   # a carrier line of no one product may be any copy's twin
        have = set(keyed)
        shown = {ln for ln, _m in po.lines}
        claimed: dict[Any, str] = {}
        for copy, found in po.copy_lines.items():
            if copy == po.carrier:
                continue
            per: dict[Any, list[tuple[str, str]]] = {}
            for ln, marks in found:
                key = product(ln) if ln in lines else None
                if key is not None:
                    per.setdefault(key, []).append((ln, marks))
            if not have <= set(per):
                continue   # the carrier's lines are not all this copy's: no proof of a twin
            for key, mine in per.items():
                if key in have or claimed.setdefault(key, copy) != copy:
                    continue
                for ln, marks in mine:
                    if ln not in shown:
                        po.lines.append((ln, marks))
                        shown.add(ln)
                        added += 1
    return added
