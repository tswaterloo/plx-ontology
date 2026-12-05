"""The record class of a business record row (``record_class``: real, pilot, test, unknown):
the one place a business record view's builder classifies its rows. The class is read from
two rules and nothing else: the BC-only rule (``bc_only``: Business Central holds the record
and no other system issued it, a pilot record) and the test rules with their named,
versioned lists (``operating.test_records``). A view registered ``classed``
(``business_views.view``) carries the class columns (``CLASS_COLS``) on every row, and a
row its builder left unclassified is ``unknown``, never guessed real (``classed_rows``)."""

from __future__ import annotations

import datetime as dt
import functools
import logging
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Sequence

if TYPE_CHECKING:
    from operating.pg.business_views import Rec, Row


def pilot_binding(binding: str) -> bool:
    """A BC record of a kind BC holds as pilot data (Sage is the system of record)."""
    return (binding or "").startswith(("bc.", "portal.bc_"))


def bc_only(members: Sequence[Rec], holds_nothing: Iterable[str] = ()) -> bool | None:
    """The one BC-only rule (a Business Central pilot record): BC holds it and no other
    system issued it, every copy BC's except copies that hold no document of their own
    (``holds_nothing``: a purchase order's never-sent draft, ``pilot_po``). None when no copy
    names the system it came from (the class is then ``unknown``, never guessed)."""
    if not members or not any(r.binding for r in members):
        return None
    if not any(pilot_binding(r.binding) for r in members):
        return False
    empty = set(holds_nothing)
    return all(pilot_binding(r.binding) or r.object_id in empty for r in members)


PILOT_DOC = ("true: a Business Central record (a pilot record: BC holds it and no other system "
             "issued it, every other copy, if any, a never-sent draft). A pilot record is a real "
             "record: counted and flagged, except that revenue and invoice totals show "
             "BC-only invoices beside the headline. record_class is the one class to filter on")
IS_TEST_DOC = ("true when a test rule marks the record (operating/test_records.py: a test name, "
               "a test/UAT/demo mark on its number, the Portal's UAT- prefix, or a named "
               "test-record list): record_class = 'test'")
RECORD_CLASS_DOC = ("the one record class every business record view carries: real, pilot (a "
                    "Business Central pilot record, see pilot), test (see is_test) or unknown "
                    "(no copy names its system). Measures leave test out by default and say "
                    "how many; pilot and unknown are counted and flagged (revenue and invoice "
                    "totals show BC-only invoices beside the headline)")
CLASS_COLS = (("pilot", "boolean", PILOT_DOC), ("is_test", "boolean", IS_TEST_DOC),
              ("record_class", "text", RECORD_CLASS_DOC))
CLASS_COLUMNS = tuple(c[0] for c in CLASS_COLS)
# a head's class columns, as a line row copies them (``Row.inherit``)
CLASS_INHERIT = tuple((c, c) for c in CLASS_COLUMNS)
UNCLASSED = "unknown"


def classify(row: Row, rd: Any, *, pilot: bool | None, labels: Iterable[str],
             parties: Iterable[str] = ()) -> str:
    """The record class of a business record row, from one rule
    (``test_records.record_class``): the test rules read the row's own ``labels`` columns
    (its numbers and names) and ``parties`` columns (its customer's or supplier's name,
    never free text) against the named test lists; ``pilot`` is the BC-only rule
    (``bc_only``; None: unknown). Sets ``pilot``, ``is_test`` and ``record_class``."""
    from operating import test_records as tr
    memo = getattr(rd, "memo", None)
    named = memo("test_records", lambda: tr.listed(None)) if callable(memo) else tr.listed(None)
    test = tr.is_test([row.values.get(c) for c in labels], named=named,
                      parties=[row.values.get(c) for c in parties])
    row.values["pilot"] = bool(pilot)
    row.values["is_test"] = test
    row.values["record_class"] = tr.record_class(test=test, pilot=pilot)
    return row.values["record_class"]


def classed_rows(name: str, fn: Callable) -> Callable:
    """``fn``'s rows, each with its record class: a row its builder left unclassified (a
    path that never called ``classify``) is ``unknown``, said in the log, never guessed real."""
    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        missed = 0
        for row in fn(rd, as_of):
            if row.values.get("record_class") is None:
                missed += 1
                row.values.update(pilot=bool(row.values.get("pilot")),
                                  is_test=bool(row.values.get("is_test")),
                                  record_class=UNCLASSED)
            yield row
        if missed:
            logging.getLogger(__name__).warning(
                "%s: %d rows left unclassified by their builder (record_class unknown)",
                name, missed)
    return rows
