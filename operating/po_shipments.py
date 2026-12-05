"""Which shipment a PO's shipped mail is of (``purchasing_loop.lifecycle_steps``): two partial
shipments are two steps, each with only its own mail's carrier, tracking and bill of lading.

A shipment is identified by a tracking number or a bill of lading; a mention naming both joins
the shipment of either. A mention naming neither (a "shipped today", a carrier alone) is no
shipment of its own: with one identified shipment it is that shipment's (its first mention, if
earlier); with none, the bare mentions are the one shipment the mail tells of; with several,
it is said apart as a mention whose shipment is not identified, never a shipment invented."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence


@dataclass
class Shipment:
    mentions: list[Any] = field(default_factory=list)
    identified: bool = True      # False: mentions whose shipment the mail does not identify


def _ids(e: Any) -> set[tuple[str, str]]:
    return {k for k in (("tracking", e.tracking.strip().upper()) if e.tracking else None,
                        ("bol", e.bol.strip().upper()) if e.bol else None) if k}


def shipments(found: Sequence[Any]) -> list[Shipment]:
    """The shipped mentions as shipments (module doc), each in order of its first mention, a
    leftover of unidentified mentions (several identified shipments) last."""
    groups: list[Shipment] = []
    keys: list[set[tuple[str, str]]] = []
    bare: list[Any] = []
    for e in sorted(found, key=lambda e: (e.day, e.said)):
        mine = _ids(e)
        if not mine:
            bare.append(e)
            continue
        hits = [i for i, k in enumerate(keys) if k & mine]
        if not hits:
            groups.append(Shipment([e]))
            keys.append(set(mine))
            continue
        first = hits[0]
        for i in reversed(hits[1:]):   # a mention naming two known ids: one shipment
            groups[first].mentions += groups.pop(i).mentions
            keys[first] |= keys.pop(i)
        groups[first].mentions.append(e)
        keys[first] |= mine
    if bare:
        if len(groups) == 1:
            groups[0].mentions += bare
        elif not groups:
            groups.append(Shipment(list(bare)))
        else:
            groups.append(Shipment(list(bare), identified=False))
    for g in groups:
        g.mentions.sort(key=lambda e: (e.day, e.said))
    return groups
