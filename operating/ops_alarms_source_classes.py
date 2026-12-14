"""``source_classes`` (``operating.ops_alarms``): every captured relation and capture-store kind
has a class (owner 12-08: staff read every business record; a table that appears later is
named to the owner, and until it is classified only full readers read it).

``operating.source_rows.unclassified`` lists every relation of the source mirror no ontology
type binds and ``ontology/source_classes.json`` does not name, and every capture-store kind
the file does not name. Any one is a breach naming them. A store that cannot be read, or a
classification file that does not load, is a breach too (fails closed, said). Short reads only:
one statement per store (the WAL rule of ``operating.source_rows``).
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from .ops_health import Check, _check
from .prose_style import some_of

NAME = "source_classes"
LABEL = "Captured tables without a reading class"
# names said in the detail (the rest counted, never dropped silently)
SHOWN = 20


def classes_check(state: Path) -> Optional[Check]:
    from . import source_rows
    if not source_rows.capture_stores(state):
        return None
    try:
        missing = source_rows.unclassified(state)
    except Exception as exc:  # noqa: BLE001 - the check could not run: a breach, said
        return _check(NAME, None, 0, True, "relations",
                      f"the classification check could not run: {type(exc).__name__}: {exc}")
    if not missing:
        return _check(NAME, 0, 0, False, "relations",
                      "every captured table and capture-store kind has a class")
    return _check(NAME, len(missing), 0, True, "relations",
                  "captured but not classified (full readers only until classified in "
                  "ontology/source_classes.json): " + some_of(missing, SHOWN))
