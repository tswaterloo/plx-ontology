"""Records' lists, from the business views' own metadata (``operating.pg.business_views``):
one spec per curated view, generated, never written per view. A view's columns (``Col``: name,
kind, its money's paired ``<col>_currency``) say what its list shows, how a cell reads (money,
date, number, yes/no, text), what it sorts and searches by, and which columns offer a filter.

The spec drives both ends: the named SQL reads ``operating.page_reads`` runs (``queries``:
one fixed statement per view, sort column and direction; filters, text and paging are bound
parameters, never spliced) and the API's list model (``operator_api.page_sql.record_list``).
A view the page door does not serve (the communications tables: each person's own door)
is not listed.

What a list shows of a view, by rule over its columns and never by its name:
- left out: the BC pilot flag, a "lines total" beside a total, a few columns curated out
  (``_OMIT``), the permission columns, ``source_systems``, the paired currency columns (shown
  inside the money), key columns (``*_handle``), lists, and explanations of how another
  column was decided (``*_basis``, ``*_note``, ``*_reason``) and how a party's copies were joined;
- kept, in the view's own order: its status columns and up to four other text columns, two dates, two money columns, two
  numbers and one yes/no column;
- filters: the view's status columns (``business_views.STATUS_COLS``) and its yes/no columns,
  each as the choices the data holds with how many each has;
- scope: a list shows the real records only, by the one record class the measures read
  (``measures.record_class_sql``: pilot and test out) and, for sales orders, the booked
  measure's own row definition (quotes out); the count says what it leaves out beside it, and
  the "scope" filter brings them back;
- text search: the kept text columns, matched by position, never as a pattern;
- default order: the newest date column first, else the first column;
- a kept status column with a ``<column>_reason`` beside it in the view (a purchase order's
  ``status_reason``, ``verdict_reason``) is read with its reason, which the cell says in words
  (``unjudged_words.reason_words``); a view with a ``pilot`` column (the BC pilot flag,
  ``po_pilot``'s one rule) is read with it, said on the row's status and offered as a yes/no
  filter, so a pilot order is never shown as a real one."""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Mapping, Optional, Sequence

# the words of a column name that read in capitals ("PO number", not "Po number")
_CAPS = frozenset({"po", "so", "qc", "ph", "uom", "id", "ar", "ap", "gl", "bc", "url"})
_TECHNICAL = re.compile(r"(_handles?|_basis|_note|_reason)$|^(merged_by|codes)$")
_HIDDEN = frozenset({"handle", "access_class", "col_class", "ai_ok", "source_systems",
                     # the BC pilot flag is a bookkeeping flag (every order's page says its own
                     # source); lines_total repeats total except where they disagree, which the
                     # order's page says
                     "pilot", "lines_total",
                     # the one record class (``test_records``): bookkeeping too, read through
                     # the measures (a test record is left out of them, said beside)
                     "record_class", "is_test"})
# Left out of one view's list by curation (live 11-23): the purchase orders' requested date is
# filled on 62 of 11,695 orders (2 of the 109 open ones) and the promised date on 1, so both
# columns read blank everywhere; the order's page still shows them where on record. The gap is
# in the sources (the late verdict says "no requested date" for 107 open orders).
_OMIT = {"purchase_orders": frozenset({"requested_date", "promised_date"}),
         # the order's liveness is read through the late measures and its page, never as
         # list columns (they do not exist in a table built before they were added)
         "sales_orders": frozenset({"open_state", "settle_days", "last_activity", "undated"})}
KEEP = {"text": 4, "date": 2, "money": 2, "number": 2, "boolean": 1}
# Curated default sorts where the first date column surfaces future placeholders or 2099
# sentinel expiry dates instead of live operational records:
# - batches: realized_date DESC NULLS LAST, scheduled_date DESC (real recent production first)
# - lots: on_hold DESC NULLS LAST, received_date DESC NULLS LAST (quarantined holds & recent receipts first)
_DEFAULT_SORT: dict[str, tuple[str, str]] = {
    "batches": ("realized_date", "desc"),
    "lots": ("on_hold", "desc"),
}
_SECONDARY_SORT: dict[tuple[str, str, str], str] = {
    ("batches", "realized_date", "desc"): '"scheduled_date" DESC NULLS LAST',
    ("lots", "on_hold", "desc"): '"received_date" DESC NULLS LAST',
}
SCOPE = "scope"            # the filter that brings the left-out kinds back (value "all")
SCOPE_ALL = "all"
SCOPE_OPTIONS = (("", "Real records only"), (SCOPE_ALL, "Include quotes, pilot and test"))
# A kind of document a view holds that its headline measure does not count, read from that
# measure's own ``where`` (never a second copy): (measure, the word the note says).
_KIND_MEASURE = {"sales_orders": ("orders_booked", "quotes")}
PILOT = "pilot"
PILOT_LABEL = "BC pilot order"
MAX_FILTER_CHOICES = 30
MAX_FILTER_VALUE = 80
MAX_SEARCH = 80


_LABEL_OVERRIDES: dict[str, str] = {
    "of_record": "Source of record",
}


def label_of(name: str) -> str:
    """A column's name as its heading: ``po_number`` is "PO number"."""
    if name in _LABEL_OVERRIDES:
        return _LABEL_OVERRIDES[name]
    words = [("%" if w == "pct" else w.upper() if w in _CAPS else w) for w in name.split("_") if w]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    kind: str            # text | date | money | number | boolean
    currency: str | None = None   # a money column's paired currency column


@dataclass(frozen=True)
class Filter:
    name: str
    label: str
    kind: str            # choice (a value of the column) | boolean


@dataclass(frozen=True)
class ListSpec:
    view: str
    title: str
    columns: tuple[Column, ...]
    search: tuple[str, ...]
    filters: tuple[Filter, ...]
    sort: str            # the default order's column
    direction: str       # asc | desc
    reasons: tuple[tuple[str, str], ...] = ()   # (status column, its reason column)
    pilot: bool = False  # the view holds the BC pilot flag (``po_pilot``)
    scoped: bool = False  # the list shows real records by default (a scope filter lifts it)

    def column(self, name: str) -> Column | None:
        return next((c for c in self.columns if c.name == name), None)

    def filter(self, name: str) -> Filter | None:
        return next((f for f in self.filters if f.name == name), None)


def _kind(raw: str) -> str | None:
    """How a business column reads in a list (None: not listed)."""
    return {"text": "text", "date": "date", "money": "money", "numeric": "number",
            "integer": "number", "boolean": "boolean"}.get(raw)


def spec_of(view: Any) -> ListSpec | None:
    """The list spec of one business view, None for a view no list is made of."""
    from operating.pg import business_views as bv
    if getattr(view, "fill", None) is not None or not getattr(view, "listed", True):
        return None   # a communications table: read through a person's own door
    names = {c.name for c in view.cols}
    kept: list[Column] = []
    used = dict.fromkeys(KEEP, 0)
    for c in view.cols:
        kind = _kind(c.kind)
        # a status column is always shown (its filter is the way into the list)
        status = kind == "text" and c.name in bv.STATUS_COLS
        if kind is None or c.name in _HIDDEN or _TECHNICAL.search(c.name) \
                or c.name in _OMIT.get(view.name, ()) \
                or (used[kind] >= KEEP[kind] and not status):
            continue
        pair = f"{c.name}_currency" if kind == "money" and f"{c.name}_currency" in names \
            else None
        if kind == "money" and pair is None:
            continue   # an amount without its currency is never shown
        used[kind] += 0 if status else 1
        kept.append(Column(c.name, label_of(c.name), kind, pair))
    if not kept:
        return None
    dates = [c.name for c in kept if c.kind == "date"]
    kept_names = {c.name for c in kept}
    default_col, default_dir = _DEFAULT_SORT.get(
        view.name, (dates[0] if dates else kept[0].name, "desc" if dates else "asc")
    )
    if default_col not in kept_names:
        default_col = dates[0] if dates else kept[0].name
        default_dir = "desc" if dates else "asc"
    filters = [Filter(c.name, label_of(c.name), "choice") for c in kept
               if c.kind == "text" and c.name in bv.STATUS_COLS]
    filters += [Filter(c.name, label_of(c.name), "boolean") for c in kept if c.kind == "boolean"]
    pilot = PILOT in names
    if pilot:
        filters.append(Filter(PILOT, PILOT_LABEL, "boolean"))
    scoped = bool(getattr(view, "classed", False)) or view.name in _KIND_MEASURE
    if scoped:
        filters.append(Filter(SCOPE, "Show", "scope"))
    reasons = tuple((c.name, f"{c.name}_reason") for c in kept
                    if c.kind == "text" and c.name in bv.STATUS_COLS
                    and f"{c.name}_reason" in names)
    return ListSpec(
        view=view.name, title=label_of(view.name), columns=tuple(kept),
        search=tuple(c.name for c in kept if c.kind == "text"), filters=tuple(filters),
        sort=default_col, direction=default_dir, reasons=reasons, pilot=pilot, scoped=scoped)


@lru_cache(maxsize=1)
def specs() -> dict[str, ListSpec]:
    """Every business view's list spec, in the registry's order."""
    from operating.pg import business_views as bv
    out: dict[str, ListSpec] = {}
    for name, view in bv.VIEWS.items():
        got = spec_of(view)
        if got is not None:
            out[name] = got
    return out


def param(filter_name: str) -> str:
    return f"f_{filter_name}"


# A yes/no filter that IS a measured fact selects with the measure's own definition (one
# definition for the page's count, the list, Insights, alerts and Ask): the batches' "on hold"
# is not the raw flag, which was true for 2,069 of 2,613 cancelled batches on 11-22.
_AS_MEASURE = {("batches", "on_hold"): "batches_on_hold"}
# A status choice that IS a measured fact reads the measure's own definition too: the late
# purchase orders' verdict is "late" for a BC-only order the measure, Home and the alerts leave
# out (a BC pilot order), so the list's own late (2 on 11-23) disagreed with Home's 1. A row
# the measure leaves out reads "<value> (not counted)" in the list, its filter and its count.
_CHOICE_AS_MEASURE = {("purchase_orders", "verdict", "late"): "late_purchase_orders"}


def measured_filters() -> list[tuple[str, str, str, str]]:
    """(view, filter column, filter value, measure) for each filter that IS a measured fact (a
    yes/no filter selects with value ``yes``): the list's count for it is that measure's count."""
    return ([(v, c, "yes", m) for (v, c), m in _AS_MEASURE.items()]
            + [(v, c, value, m) for (v, c, value), m in _CHOICE_AS_MEASURE.items()])
# The days a row is late, as the list reads and sorts them: only the days of a row the late
# measure counts (live: open, not stale, not a copy, not a quote), never the raw column, so a
# sort by lateness puts the live rows first however many dead rows are older.
_LIVE_DAYS = {("sales_orders", "days_late"): "late_orders",
              ("purchase_orders", "days_late"): "late_purchase_orders"}


# A lot's state is stored without the date (``business_views_stock.lot_status``): a released
# lot whose expiry has passed is "expired" from that day, judged when it is read (the
# company's day), so a lot never reads "released" for the days between two rebuilds. The one
# statement every reader of ``lots.status`` uses: the lists, their filters and choices, the
# lot's page and the Ask dictionary.
LIVE_STATE = frozenset({("lots", "status")})


def lot_state_sql(status: str = '"status"', expiry: str = '"expiry_date"') -> str:
    return (f"(CASE WHEN {status} = 'released' AND {expiry} < "
            f"(now() AT TIME ZONE 'America/New_York')::date THEN 'expired' ELSE {status} END)")


LOT_STATE_SQL = lot_state_sql()


# A yes/no column a row may leave empty (NULL: not recorded) offers a third choice, never
# dropping those rows from "yes" and "no" silently; a measured fact (above) has no empty.
UNKNOWN = "unknown"
UNKNOWN_LABEL = "Not recorded"


def boolean_values(view: str, name: str) -> tuple[tuple[str, str], ...]:
    """The choices of a yes/no filter: yes, no and, for a stored column, not recorded."""
    base = (("yes", "Yes"), ("no", "No"))
    return base if (view, name) in _AS_MEASURE or name == PILOT else base + (
        (UNKNOWN, UNKNOWN_LABEL),)


def shown_sql(view: str, column: str) -> str:
    """The SQL for a column as the list reads it: the stored column, or its measured value."""
    from operating import measures
    if (view, column) in LIVE_STATE:
        return LOT_STATE_SQL
    live = _LIVE_DAYS.get((view, column))
    if live is not None:
        return (f"(CASE WHEN coalesce({measures.where_sql(live)}, false) "
                f"THEN \"{column}\" END)")
    for (v, c, value), measure in _CHOICE_AS_MEASURE.items():
        if (v, c) == (view, column):
            return (f"(CASE WHEN \"{c}\" = '{value}' AND NOT coalesce("
                    f"{measures.where_sql(measure)}, false) THEN '{value} (not counted)' "
                    f"ELSE \"{c}\" END)")
    return f'"{column}"'


def _pilot_sql(view: str) -> str:
    """The BC pilot flag of a row of ``view`` (``po_pilot``'s one rule, NULL-safe)."""
    from operating.po_pilot import bc_pilot_po_sql
    return bc_pilot_po_sql(view)


def _left_out_kind(view: str) -> str:
    """SQL: why a row of ``view`` is not a real record (its kind: 'quotes', 'test', 'pilot'),
    NULL when it is one. The class is the measures' own (``record_class_sql``); a kind the
    headline measure does not count is that measure's own ``where``."""
    from operating import measures
    whens = []
    if view in _KIND_MEASURE:
        measure, word = _KIND_MEASURE[view]
        whens.append(f"WHEN NOT coalesce({measures.base_where_sql(measure)}, true) THEN '{word}'")
    cls = measures.record_class_sql(view)
    return (f"CASE {' '.join(whens)} WHEN {cls} = 'test' THEN 'test' "
            f"WHEN {cls} = 'pilot' THEN 'pilot' END")


def _scope_open(spec: ListSpec) -> str:
    """SQL: the scope is lifted (the reader asked for every kind)."""
    pilot = f" OR %({param(PILOT)})s <> ''" if spec.pilot else ""
    return f"(%({param(SCOPE)})s = '{SCOPE_ALL}'{pilot})"


def _scope_term(spec: ListSpec) -> str:
    return f"({_scope_open(spec)} OR {_left_out_kind(spec.view)} IS NULL)"


def _where(spec: ListSpec, scoped: bool = True) -> str:
    from operating import measures
    terms = []
    if spec.search:
        hay = " || ' ' || ".join("coalesce(\"%s\", '')" % c for c in spec.search)
        terms.append(f"(%(q)s = '' OR position(lower(%(q)s) IN lower({hay})) > 0)")
    for f in spec.filters:
        p = param(f.name)
        if f.kind == "scope":
            if scoped:
                terms.append(_scope_term(spec))
            continue
        if f.name == PILOT and spec.pilot:
            terms.append(f"(%({p})s = '' OR {_pilot_sql(spec.view)} = (%({p})s = 'yes'))")
            continue
        measure = _AS_MEASURE.get((spec.view, f.name))
        if measure is not None and f.kind == "boolean":
            terms.append(f"(%({p})s = '' OR coalesce({measures.where_sql(measure)}, false) = "
                         f"(%({p})s = 'yes'))")
            continue
        terms.append(f"(%({p})s = '' OR {shown_sql(spec.view, f.name)} = %({p})s)"
                     if f.kind == "choice" else
                     f"(%({p})s = '' OR (%({p})s = '{UNKNOWN}' AND \"{f.name}\" IS NULL) OR "
                     f"(%({p})s IN ('yes', 'no') AND \"{f.name}\" = (%({p})s = 'yes')))")
    return " AND ".join(terms) or "true"


def scope_params(spec: ListSpec) -> tuple[str, ...]:
    """The parameters of the default scope alone (what a filter's counts are read with)."""
    return (param(SCOPE),) + ((param(PILOT),) if spec.pilot else ()) if spec.scoped else ()


def params_of(spec: ListSpec, *extra: str) -> tuple[str, ...]:
    return ("q",) * bool(spec.search) + tuple(param(f.name) for f in spec.filters) + extra


def list_name(view: str, sort: str, direction: str) -> str:
    return f"list__{view}__{sort}__{direction}"


def queries() -> dict[str, Any]:
    """The named page reads every list takes: its rows (per sort column and direction), its
    count and the choices of its filters."""
    from operating.page_reads import MAX_ROWS, Query
    out: dict[str, Any] = {}
    for spec in specs().values():
        shown = {c.name: shown_sql(spec.view, c.name) for c in spec.columns}
        select = ", ".join(f'"{n}"' if x == f'"{n}"' else f'{x} AS "{n}"'
                           for n, x in shown.items()) + "".join(
            f', "{c.currency}"' for c in spec.columns if c.currency) + "".join(
            f', "{reason}"' for _col, reason in spec.reasons) + (
            f", {_pilot_sql(spec.view)} AS \"{PILOT}\"" if spec.pilot else "")
        where = _where(spec)
        for c in spec.columns:
            for direction in ("asc", "desc"):
                secondary = _SECONDARY_SORT.get((spec.view, c.name, direction))
                order_by = (
                    f'"{c.name}" {direction.upper()} NULLS LAST, {secondary}, handle'
                    if secondary
                    else f'"{c.name}" {direction.upper()} NULLS LAST, handle'
                )
                out[list_name(spec.view, c.name, direction)] = Query(
                    f"SELECT {select}, handle, withheld FROM {spec.view} WHERE {where} ORDER BY "
                    f"{order_by} LIMIT %(limit)s OFFSET "
                    "%(offset)s", params_of(spec, "limit", "offset"), MAX_ROWS)
        out[f"list__{spec.view}__count"] = Query(
            f"SELECT count(*) AS n FROM {spec.view} WHERE {where}", params_of(spec))
        if spec.scoped:
            # what the scope leaves out of the rows the other filters and the search match
            out[f"list__{spec.view}__left_out"] = Query(
                f"SELECT scope_kind AS kind, count(*) AS n FROM (SELECT {_left_out_kind(spec.view)} AS scope_kind "
                f"FROM {spec.view} WHERE {_where(spec, scoped=False)}) k WHERE scope_kind IS NOT NULL "
                f"AND NOT {_scope_open(spec)} GROUP BY 1 ORDER BY 2 DESC, 1", params_of(spec), 8)
        choices = [f for f in spec.filters if f.kind == "choice"]
        if choices:
            # the counts beside each option are of the rows the list shows: the same scope
            scope = f" AND {_scope_term(spec)}" if spec.scoped else ""
            out[f"list__{spec.view}__choices"] = Query(" UNION ALL ".join(
                f"(SELECT '{f.name}' AS col, {shown_sql(spec.view, f.name)}::text AS value, "
                f"count(*) AS n FROM {spec.view} WHERE \"{f.name}\" IS NOT NULL{scope} GROUP BY 2 "
                f"ORDER BY 3 DESC, 2 "
                f"LIMIT {MAX_FILTER_CHOICES})" for f in choices), scope_params(spec),
                MAX_FILTER_CHOICES * len(choices))
    return out


def invoices_note(invoices: Sequence[Mapping[str, Any]]) -> str:
    """The basis of "Still owed" (the invoice's own Sage receivable document: open, its amount
    due; settled, 0) and, where it is blank, that it is not known (no receivable held, or the
    reader may not read it) rather than 0."""
    if not invoices:
        return "No invoices."
    note = "Still owed is the amount due on the invoice's own Sage receivable document (0 once settled)."
    if any(i.get("remaining") is None for i in invoices):
        note += " Blank where it is not known (no receivable held, or you may not read it): not 0."
    return note


def left_out_note(shown: int, left_out: Sequence[tuple[str, int]], has_rows: bool,
                  tail: str = "not shown (the Show filter includes them)") -> Optional[str]:
    """What a list's default scope leaves out, said beside its count: "75,138 shown; 1,500 quotes,
    142 pilot and 40 test not shown (Show: include them)". Nothing when it leaves out nothing.
    ``tail``: how the reader gets them back, where the list has no Show filter."""
    parts = []
    if not has_rows:
        parts.append("Nothing on record matches these filters.")
    if left_out:
        kinds = ", ".join(f"{n:,} {kind}" for kind, n in left_out)
        parts.append(f"{shown:,} shown; {kinds} {tail}.")
    return " ".join(parts) or None
