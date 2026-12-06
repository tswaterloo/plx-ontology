"""One rule for adding up figures that carry a currency or a unit of measure: a sum over rows
holding more than one currency, or more than one unit, is never one number. It is split per
currency and unit (``split``) or refused with the stated reason (``refusal``). No model is
involved, and every host renderer that totals rows (the Ask's references, the report model's
totals) goes through here, so the rule is read one way.

A row with no stated currency or unit beside rows that state one is a mix too: its amount
cannot be placed in either, so it is never folded into the stated one."""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Optional

Key = tuple[Optional[str], Optional[str]]   # (currency, unit); None: not stated


def _clean(text: object) -> Optional[str]:
    cleaned = str(text).strip() if text is not None else ""
    return cleaned or None


def split(figures: Iterable[tuple[Decimal, object, object]]) -> dict[Key, Decimal]:
    """Each ``(amount, currency, unit)`` summed under its own (currency, unit): the parts of
    the one total that may not be added to each other."""
    parts: dict[Key, Decimal] = {}
    for amount, currency, unit in figures:
        code = _clean(currency)
        key = (code.upper() if code else None, _clean(unit))
        parts[key] = parts.get(key, Decimal(0)) + amount
    return parts


def refusal(parts: Iterable[Key], noun: str = "amounts") -> Optional[str]:
    """Why these parts are no single total, or None when they are one currency and one unit
    (or none stated throughout). ``parts`` are the keys ``split`` returned."""
    keys = list(parts)
    currencies = {c for c, _ in keys}
    units = {u for _, u in keys}
    if len(currencies) > 1:
        said = ", ".join(sorted(c or "none stated" for c in currencies))
        return f"those {noun} are in several currencies ({said})"
    if len(units) > 1:
        said = ", ".join(sorted(u or "unit not recorded" for u in units))
        return f"those {noun} are in several units ({said})"
    return None


def one(figures: Iterable[tuple[Decimal, object, object]], noun: str = "amounts"
        ) -> tuple[Decimal, Key]:
    """The single total and its (currency, unit), or ``ValueError`` saying why there is none."""
    parts = split(figures)
    why = refusal(parts, noun)
    if why is not None:
        raise ValueError(why)
    (key, total), = parts.items()
    return total, key
