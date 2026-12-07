"""The record class of a business record row (``record_class``: real, pilot, test, unknown):
the one place a business record view's builder classifies its rows. The class is read from
two rules and nothing else: the BC-only rule (``bc_only``: Business Central holds the record
and no other system issued it, a pilot record) and the test rules with their named,
versioned lists (``operating.test_records``). Every view is a business record view and
carries the class columns (``CLASS_COLS``) on every row unless it says why its rows are no
business record (``business_views.view(unclassed=...)``, contract C3). A row its builder
did not classify is classed by the default rule (``classed_rows``: ``bc_only`` of the row's
copies, or of its head's for a line view, and the test rules on the view's ``labels`` and
``parties`` columns, ``default_rule``); a row no copy of which names its system is
``unknown``, never guessed real.

A master record (a customer, product or supplier: ``business_views.view(master=...)``) is
pilot by inference only, so the BC-only rule alone never hides one that is used: a BC-only
master row is pilot only when nothing shows real use of it (``real_use``): no record of
another type linked to it at a settled tier is, or belongs to (its head, their identity
copies), a record of Sage, FileMaker or the Portal (an order, invoice, PO, receipt,
shipment; BC's own reference tables show nothing), and no real row of the
view holds the same key (``master``'s key columns: its code, or a ``party_keys`` group). Evidence that cannot
be read leaves the row visible (not pilot): hiding a real record is the worse error. A
document (order, invoice, PO) keeps the BC-only rule as it is."""

from __future__ import annotations

import datetime as dt
import functools
import logging
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Sequence

if TYPE_CHECKING:
    from operating.pg.business_views import Rec, Row


PILOT_PREFIXES = ("bc.", "portal.bc_")   # the bindings of BC records (also ``other_records``' SQL)


def pilot_binding(binding: str) -> bool:
    """A BC record of a kind BC holds as pilot data (Sage is the system of record)."""
    return (binding or "").startswith(PILOT_PREFIXES)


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
             "issued it, every other copy, if any, a never-sent draft; a customer, product or "
             "supplier only when no other system's record uses it or shares its key). A pilot record is a real "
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
# the columns naming a record's counterparty (``classify``'s ``parties``: a party's name is
# judged as a name, its "(DO NOT USE)" a retired card) and its own name (a label)
PARTY_COLS = ("customer", "supplier", "vendor")
NAME_LABELS = ("name", "item_name")


def default_rule(cols: Sequence[str], *, numbers: Iterable[str], party_view: bool,
                 child: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(labels, parties) a view's rows are judged on when its builder does not classify
    them: its own number columns (``numbers``: ``business_views.NUMBER_COLS``) and its own
    name; its counterparty's name. A party view (customers, suppliers: its rows are the
    parties) judges its name as a party's; a line view (``child``) judges only its head's
    numbers it carries, never another record's party (a lot's supplier on a batch line)."""
    own = list(cols)
    nums = set(numbers)
    labels = tuple(c for c in own if c in nums or (c in NAME_LABELS and not party_view
                                                    and not child))
    if child:
        return labels, ()
    parties = tuple(c for c in own if c in PARTY_COLS)
    if party_view and "name" in own:
        parties = ("name", *parties)
    return labels, parties


def row_pilot(row: Row, head_type: str | None = None) -> bool | None:
    """The BC-only rule (``bc_only``) of a row made by ``business_views.Row``: of its head's
    copies when the view is a line view whose head (a thing of ``head_type``) was read into
    the row, else of the row's own copies; None when the row names none."""
    if head_type:
        for thing in getattr(row, "joined", ()):
            if thing.members and thing.rep.object_type == head_type:
                return bc_only(thing.members)
    return bc_only(getattr(row, "members", ()))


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


# the link tiers whose links show a record in use (lead links are unsettled: no evidence)
USE_TIERS = ("verified", "reviewed", "corroborated", "stored_by_text_join")
# the systems whose records show real use (``order_value.record_system``): never BC's own
# reference tables (``gen.bc.*``: units of measure, categories), never mail
REAL_SYSTEMS = ("sage", "filemaker", "portal")
_CHUNK = 500


def _key(value: Any) -> str | None:
    return value.strip().upper() if isinstance(value, str) and value.strip() else None


def real_system(binding: str | None) -> bool:
    """A record of a business system other than BC (``REAL_SYSTEMS``), no pilot copy."""
    from operating.order_value import record_system
    return record_system(binding) in REAL_SYSTEMS and not pilot_binding(binding or "")


def _ends(rd: Any, ids: Iterable[str], near: str, far: str, tiers: Sequence[str],
          types: Sequence[str] = ()) -> Iterator[tuple[str, str, str, str]]:
    """(id, the other end, its type, its binding) of the live links at ``tiers`` (of
    ``types`` when given) whose ``near`` end is one of ``ids``: ``_CHUNK`` ids a query, on
    the links' (id, link type) indexes."""
    from operating.pg.business_views import _binds, _marks
    ids = sorted(set(ids))
    only = f" AND l.link_type IN ({_marks('y', types)})" if types else ""
    for i in range(0, len(ids), _CHUNK):
        part = ids[i:i + _CHUNK]
        yield from ((r[0], r[1], r[2], r[3]) for r in rd.conn.execute(
            f"SELECT l.{near}, l.{far}, o.object_type, o.binding_id FROM links l JOIN objects o "
            f"ON o.object_id = l.{far} WHERE l.{near} IN ({_marks('i', part)}) AND "
            f"l.superseded_at IS NULL AND l.tier IN ({_marks('t', tiers)}){only}",
            {**_binds("i", part), **_binds("t", tiers), **_binds("y", types)}))


def used_elsewhere(rd: Any, object_type: str, ids: Iterable[str]) -> set[str]:
    """The records of ``ids`` (of ``object_type``) a business system other than BC uses:
    a record of another type linked to one at a settled tier (``USE_TIERS``) is a use when
    it, a record of a third type it links to (its head: a line's order), or a same-type
    record either is identity-linked to (an order's Portal or Sage copy) is of such a system
    (``real_system``): a BC line of an order the Portal also holds uses its item. Three
    bounded steps (``_ends``), read once per view build."""
    from operating.pg.business_views import IDENTITY_TIERS
    both = (("to_object", "from_object"), ("from_object", "to_object"))
    used: set[str] = set()
    of: dict[str, set[str]] = {}      # a linked record -> the ids it may show in use
    kind: dict[str, str] = {}
    for near, far in both:
        for m, r, ty, binding in _ends(rd, ids, near, far, USE_TIERS):
            if ty == object_type:
                continue
            if real_system(binding):
                used.add(m)
            of.setdefault(r, set()).add(m)
            kind[r] = ty
    heads: dict[str, set[str]] = {}
    for r, h, ty, binding in _ends(rd, [r for r, ms in of.items() if ms - used],
                                   "from_object", "to_object", USE_TIERS):
        if ty in (object_type, kind[r]):
            continue
        if real_system(binding):
            used |= of[r]
        heads.setdefault(h, set()).update(of[r])
        kind.setdefault(h, ty)
    for h, ms in heads.items():
        of.setdefault(h, set()).update(ms)
    todo = [r for r, ms in of.items() if ms - used]
    # the identity link types of those records' types only (``Reader.identity_types``): a
    # record many others reference (a unit of measure) is never read whole
    types = sorted({lt for k in {kind[r] for r in todo} for lt in rd.identity_types(k)})
    for near, far in both if todo and types else ():
        for r, _t, ty, binding in _ends(rd, todo, near, far, IDENTITY_TIERS, types):
            if ty == kind[r] and real_system(binding):
                used |= of[r]
    return used


def real_use(name: str, rows: Sequence[Row], rd: Any, object_type: str,
             keys: Sequence[str], labels: Sequence[str], parties: Sequence[str]) -> int:
    """Master record rows (module doc): each pilot row showing real use (a record of another
    system links it, ``used_elsewhere``; a real row of the view holds its key, a ``keys``
    column's value, or names it in a list column such as ``party_handles``) is classed
    again as not pilot; evidence unreadable: every one. Returns how many."""
    pilots = [r for r in rows if r.values.get("pilot")]
    if not pilots:
        return 0
    real = [r for r in rows if r.values.get("record_class") == "real"]
    handles = {r.handle for r in real}
    held = {k: {_key(r.values.get(k)) for r in real} - {None} for k in keys}
    try:
        used: set[str] | None = used_elsewhere(rd, object_type, (
            m.object_id for r in pilots for m in getattr(r, "members", ())
            if m.object_type == object_type))
    except Exception as exc:  # noqa: BLE001 - fail open: never hide what may be real
        logging.getLogger(__name__).warning("%s: use of BC-only records unread (%s): none "
                                            "classed pilot", name, type(exc).__name__)
        used = None
    shown = 0
    for r in pilots:
        twin = any(bool(handles & set(v)) if isinstance(v := r.values.get(k), (list, tuple))
                   else _key(v) in held[k] for k in keys)
        if used is None or twin or any(m.object_id in used for m in getattr(r, "members", ())):
            classify(r, rd, pilot=False, labels=labels, parties=parties)
            shown += 1
    logging.getLogger(__name__).info("%s: %d BC-only rows in real use (not pilot), %d pilot",
                                     name, shown, len(pilots) - shown)
    return shown


def classed_rows(name: str, fn: Callable) -> Callable:
    """``fn``'s rows, each with its record class: a row its builder did not classify (a
    view whose builder never calls ``classify``, or a path of one that does not) is classed
    by the default rule of view ``name`` (``View.labels``, ``View.parties``, ``View.head``;
    ``row_pilot``); one whose copies name no system is ``unknown``, said in the log, never
    guessed real."""
    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        from operating.pg.business_views import VIEWS
        v = VIEWS.get(name)
        labels, parties = (v.labels, v.parties) if v is not None else ((), ())
        head = VIEWS.get(v.head) if v is not None and v.head else None
        head_type = head.reads[0] if head is not None and head.reads else None
        master = v.master if v is not None else ()
        unread, held = 0, []
        for row in fn(rd, as_of):
            if row.values.get("record_class") is None and classify(
                    row, rd, pilot=row_pilot(row, head_type), labels=labels,
                    parties=parties) == UNCLASSED:
                unread += 1
            if not master:
                yield row
            else:
                held.append(row)
        if master:   # a master view's rows: pilot only without evidence of use (``real_use``)
            real_use(name, held, rd, v.reads[0], master, labels, parties)
            yield from held
        if unread:
            logging.getLogger(__name__).warning(
                "%s: %d rows name no system of their own (record_class unknown)", name, unread)
    return rows
