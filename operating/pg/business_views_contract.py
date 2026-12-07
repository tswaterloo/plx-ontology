"""The business views' contract: what every row of every view holds to by construction,
made where the framework makes a row (``business_views.view``, ``Row``, ``pick``, ``money``),
never per view. Split out of ``business_views`` with the conversion layer it applies in
(``_text``, ``to_decimal``, ``to_date``, ``to_currency``, ``money``); ``business_views``
re-exports every name here, so a view module reads them from there as before.

* C3, class: every view whose rows are business records is classed by default
  (``record_class.classed_rows``; ``business_views.view(unclassed=...)`` says why a view is
  not).
* C5, unknown is NULL: a value a source writes into a field nobody filled (its declared
  blank, ``BLANKS``: one rule per source binding and field kind, each with the source's own
  signal that the value means "not entered") is no value. The one reading of a cell
  (``business_views.pick``, the first copy stating a property, and ``money``) reads a
  declared blank as stated by none: the next copy's value is read, else the column is
  NULL, never the default. A date a source writes as ``0`` is no date (``to_date``). A real
  0 (a free line, a paid invoice) is no declared blank and stays 0; a 0 whose meaning the
  source does not say is left as it is (never guessed blank). A rule may hold only on a
  record whose other cells say so (``Blank.when``: a Sage miscellaneous-charge line's 0 unit
  price). Which columns are often 0 and what each 0 means (blank, real or ambiguous) is
  declared per column in ``business_views_zeros`` and measured after every build. A view
  that declares which columns a basis vouches for (``view(stated=...)``) never serves
  ``stated`` beside a NULL value: the basis is emptied and the count said (``stated_rows``).
* C4, units: every quantity column states its unit, as money its currency: a sibling unit
  column, a fixed unit with its basis, or a declared unknown with the reason
  (``business_views_units``); an unpaired one is a gap reported in ``column_health`` and
  failed by ``test_view_contract``, never a failed build.
* C6, links: every ``<name>_handle`` column is a declared link to one view
  (``business_views_links.LINK_TARGETS``); ``column_health`` reads each link's non-null and
  match share and ``link_coverage`` alarms when one falls (``LINK_DROP``).
* C7, marks: a column computed from several cells carries every input cell's markings, as
  the one marking set a reader must hold (``union_marks``: ``Row.mark``, ``Row.read_cell``,
  ``Row.derive``), never the first input's only.
* C1, grain: every record view declares the columns one row of it is complete and unique on
  (``view(grain=...)``; ``RECORD_GRAIN`` where a row is one source record, a line or a scan,
  no business column numbering it); a view without one is refused. After a build the grain
  is measured in one statement (``grain_sql``) and written beside the columns' health
  (``business_views.column_health``, kind ``GRAIN_KIND``: rows missing a key part, keys held
  by more than one row), never failing the build for it. A key part whose NULL is itself a
  value of the key (a whole item's monthly count has no supplier) is declared with the reason
  (``GRAIN_NULLABLE``); rows the source holds twice that no column of the view tells apart are
  declared with the evidence (``SOURCE_DUPLICATES``), kept and counted, never collapsed.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import functools
import json
import logging
import re
from typing import TYPE_CHECKING, Any, Callable, Iterator, Sequence

if TYPE_CHECKING:
    from operating.pg.business_views import Cell, Rec, Row

BUSINESS_TZ = "America/New_York"


# --------------------------------------------------------------------------- C5 blanks

PRICE, CREDIT_LIMIT, COST, DATE = "price", "credit_limit", "cost", "date"
QUANTITY, AMOUNT = "quantity", "amount"
FIELD_KINDS = (PRICE, CREDIT_LIMIT, COST, QUANTITY, AMOUNT, DATE)


@dataclass(frozen=True)
class Blank:
    """A value a source writes into a field nobody filled (its default): no value.

    ``binding``: the source binding (``Rec.binding``) whose default it is (a trailing ``.``
    or ``_`` names every binding of that prefix); ``kind``: the field kind (``FIELD_KINDS``);
    ``values``: the default as the source writes it; ``signal``: the source's own evidence
    that the value means "not entered"; ``fields``: the source field paths
    (``Cell.field_path``) holding it (a date rule holds for every date field); ``when``:
    (property, value) pairs another cell of the same record must state for the rule to hold
    (numbers compared as numbers, text case-insensitively; a trailing ``?`` accepts the
    property absent or equal to the value before ``?``; a leading ``>=`` requires a date or
    number at or above the bound); a rule with a condition never holds where the record is
    not at hand."""
    binding: str
    kind: str
    values: tuple[str, ...]
    signal: str
    fields: tuple[str, ...] = ()
    when: tuple[tuple[str, str], ...] = ()


BLANKS: tuple[Blank, ...] = (
    Blank("bc.customers", CREDIT_LIMIT, ("0",),
          "Business Central's Credit Limit (LCY) is 0 by default and 0 means no credit limit "
          "is set (BC runs no credit check at 0): a 0 states no limit, never a limit of 0 "
          "(all 3,038 customer rows Business Central holds state 0: biz.customers, 12-06)", ("row.creditLimit",)),
    Blank("bc.items", PRICE, ("0",),
          "Business Central's item card Unit Price is 0 by default: a card nobody priced (the "
          "Portal writes the card from the product's own per-unit figures, "
          "portal.bc_item_card_price_per_base_uom, and the same card's unitCost 0 is read as "
          "no cost by the schema, AUD-08); a card price is a default for document lines, "
          "never a sale (12,147 of 16,782 cards state 0, 12-06)", ("row.unitPrice",)),
    Blank("portal.sage_oe_invoice_detail", COST, ("0",),
          "Sage OE writes unit cost 0 on an invoice line it holds no cost for: the line's own "
          "economics read it as cost_unknown, never a cost of 0 (business_views."
          "line_economics; 76,248 of 242,579 lines, 12-06)", ("row.cosuntcst",)),
    Blank("gen.sage.ic_item_location", COST, ("0",),
          "Sage IC states standard cost 0 on an item location nobody set a standard cost for: "
          "2,288 of 2,301 item locations state 0 and only 13 a standard (biz.item_stock_by_"
          "location, 12-07), so 0 is the field's unset default: a 0 states no standard cost, "
          "never a cost of 0", ("row.stdcost",)),
    Blank("gen.sage.ic_item_location", QUANTITY, ("0",),
          "Sage IC's committed quantity (qtycommit) is a field this installation never fills: "
          "it states 0 on all 2,301 item locations (biz.item_stock_by_location, 12-07) while "
          "the same records state quantities on sales orders on 358 and on order on 37, so a "
          "0 there is the field's default and no commitment figure: a 0 states no committed "
          "quantity, never one of 0", ("row.qtycommit",)),
    Blank("portal.sage_", DATE, ("0", "00000000"),
          "Sage writes 0 into a YYYYMMDD date field nobody filled (a document's paid, expiry "
          "or due date): no date. 0 is never a date in any source, so to_date reads it as "
          "none wherever it comes from"),
    Blank("gen.public.project", QUANTITY, ("0",),
          "FileMaker's project brief numbers are filled on 2026 projects only, and there 0 "
          "never stands beside a stated brief figure: of the 20 projects stating a MOQ, the "
          "12 at 0 state no target price above 0 (9 state 0), and all 7 case quantities of 0 "
          "are on them, while the 8 with a MOQ above 0 state neither a target price nor a "
          "case quantity of 0 (biz.projects, 12-07): a 0 is the brief's unfilled default",
          ("row.moq", "row.packmcqty")),
    Blank("gen.public.project", PRICE, ("0",),
          "FileMaker's project target price is 0 on 9 of 10 zero-price projects whose brief "
          "also states MOQ 0 (never 0 beside a MOQ above 0; 1 project with no MOQ states 0 "
          "beside 4 with no MOQ stating a positive target price, so that 1 stays, biz.projects "
          "12-07): when MOQ is 0, target price 0 is the brief's unfilled default",
          ("row.targetprice",), when=(("moq", "0"),)),
    Blank("portal.app_quote", AMOUNT, ("0",),
          "The Portal states a quote's total 0 on a draft nobody priced: all 5 Portal quotes "
          "are DRAFT and every one states 0 (biz.quotes, 12-07); no Portal quote ever states a "
          "total, so 0 is the field's default, never a quote worth 0", ("row.total_amount",)),
    Blank("portal.app_purchase_order_line", PRICE, ("0",),
          "A Portal purchase order line stating 0 ordered with nothing received or invoiced "
          "states its price and total 0 as the line's unfilled default: of 4,076 'stated' "
          "Portal lines at price 0, 3,918 state 0 ordered, 3,906 of them also 0 or absent "
          "received and invoiced (the 12 with received quantity stay; biz.purchase_order_lines, "
          "12-07). A 0 price beside ordered, received or invoiced quantity stays a value",
          ("row.unit_price", "row.total_price"),
          when=(("ordered_quantity", "0"), ("received_quantity", "0?"),
                ("invoiced_quantity", "0?"))),
    Blank("portal.sage_oe_order_detail", PRICE, ("0",),
          "Sage OE's miscellaneous-charge line (line type 2) carries no item unit price: all "
          "36,323 such lines state unit price 0 with 0 ordered, 0 line amount and no item "
          "(biz.sales_order_lines, 12-07), so 0 there is the unused field. An item line's 0 "
          "(line type 1) is a value: 24,024 of the 27,441 shipped and invoiced ones were "
          "invoiced at 0 too", ("row.unitprice",), when=(("line_type", "2"),)),
    Blank("portal.sage_oe_order_detail", QUANTITY, ("0",),
          "Sage OE's miscellaneous-charge line (line type 2) carries no item quantity: all "
          "36,323 such lines state 0 ordered (origqty), 0 shipped (qtyshptodt) and 0 "
          "outstanding (qtyordered) with no item (biz.sales_order_lines, 12-07), so 0 there "
          "is the unused field while item lines (line type 1) keep their 0 quantities",
          ("row.origqty", "row.qtyshptodt", "row.qtyordered"), when=(("line_type", "2"),)),
    Blank("portal.fm_assembly_order", QUANTITY, ("0",),
          "FileMaker's expected production quantity (qtymanufold) stopped being filled from "
          "2025 on: every order scheduled 2025-01-01 onward states 0 (3,195 of 3,195, none "
          "above 0; biz.assembly_orders, 12-07), whereas earlier years routinely stated "
          "positive values (7,630 positive vs 607 zero before 2025, which stay)",
          ("row.qtymanufold",), when=(("scheduled_date", ">=2025-01-01"),)),
    Blank("portal.app_manufacturing_order", QUANTITY, ("0",),
          "The Portal's copy of the expected yield (yield_expected) states 0 on every order "
          "scheduled from 2025-01-01 onward (3,195 of 3,195, none above 0; biz.assembly_orders, "
          "12-07), matching FileMaker's unfilled default since 2025 while leaving pre-2025 "
          "orders (where positive expected yields were normal) untouched",
          ("row.yield_expected",), when=(("scheduled_date", ">=2025-01-01"),)),
    Blank("gen.public.inventory_", QUANTITY, ("0",),
          "FileMaker's month count states on order (amtordered_c) 0 while goods are on order: "
          "of 12,810 months receiving a raw material or packaging whose previous month states "
          "on order, 12,077 stated 0 and 733 more than 0; per supplier item 5,181 of 7,099 "
          "(biz.stock_monthly, 12-07). A 0 is the calculation's empty result, not 'nothing on "
          "order'", ("row.amtordered_c",)),
    Blank("gen.public.packaging_inventory", QUANTITY, ("0",),
          "FileMaker's packaging month count states on order (amtordered_c) 0 on 120,648 of "
          "125,671 months and receipts follow a month stating 0 (the raw material rule's "
          "evidence, measured on raw materials and packaging together, biz.stock_monthly "
          "12-07): a 0 is no on-order figure", ("row.amtordered_c",)),
)

@dataclass(frozen=True)
class StatedCurrency:
    """The currency taken for the money of a field its record carries no currency cell for:
    ``binding`` (as ``Blank.binding``), ``fields`` (``Cell.field_path``), ``code``, the
    ``signal`` (what shows it) and the ``basis`` a view serves beside it (inferred: read from
    another record's currency, never stated by the source record itself)."""
    binding: str
    fields: tuple[str, ...]
    code: str
    signal: str
    basis: str = "inferred_home_currency"


CURRENCIES: tuple[StatedCurrency, ...] = (
    StatedCurrency(
        "gen.sage.ic_item_location",
        ("row.stdcost", "row.recentcost", "row.lastcost", "row.totalcost"), "CAD",
        "INFERRED, not stated: Sage keeps item costs in its company's home currency and an "
        "item location record carries no currency field; the Sage invoice lines state their cost in the home "
        "currency, from the invoice header's own home currency, and every line that states one "
        "states CAD (live biz.sales_invoice_lines 12-07: 166,125 CAD, 0 other, 78,396 "
        "blank)"),
)


def inferred_currency(binding: str | None, cell: Cell | None) -> StatedCurrency | None:
    """The ``CURRENCIES`` rule taking a currency for ``cell`` of a record of ``binding``."""
    if cell is None or not binding:
        return None
    for rule in CURRENCIES:
        if cell.field_path in rule.fields and _of_binding(rule, binding):
            return rule
    return None


def stated_currency(binding: str | None, cell: Cell | None) -> str | None:
    """The currency ``CURRENCIES`` takes for ``cell`` of a record of ``binding``, or None."""
    rule = inferred_currency(binding, cell)
    return rule.code if rule is not None else None


DATE_BLANKS = frozenset(v for b in BLANKS if b.kind == DATE for v in b.values)
# the numeric rules by source field path (``declared_blank`` is on every ``pick``)
_BY_FIELD: dict[str, tuple[Blank, ...]] = {}
for _b in BLANKS:
    if _b.kind != DATE:
        for _f in _b.fields:
            _BY_FIELD[_f] = (*_BY_FIELD.get(_f, ()), _b)


def _of_binding(blank: Blank, binding: str) -> bool:
    b = blank.binding
    return binding == b or (b.endswith((".", "_")) and binding.startswith(b))


def _states(rec: Rec | None, prop: str, want: str) -> bool:
    """Whether ``rec`` states ``want`` in ``prop`` (numbers as numbers, text case-folded;
    trailing ``?`` accepts the property absent or matching; leading ``>=`` compares as date or
    number)."""
    if rec is None:
        return False
    optional = want.endswith("?")
    target = want[:-1] if optional else want
    cell = rec.cell(prop)
    if cell is None or (cell.num is None and _text(cell.value) is None):
        return optional
    if target.startswith(">="):
        bound = target[2:]
        bound_date = to_date(bound)
        if bound_date is not None:
            have_date = to_date(cell.value)
            return have_date is not None and have_date >= bound_date
        bound_num = to_decimal(bound)
        have_num = to_decimal(cell.num if cell.num is not None else cell.value)
        return bound_num is not None and have_num is not None and have_num >= bound_num
    have = to_decimal(cell.num if cell.num is not None else cell.value)
    if have is not None and to_decimal(target) is not None:
        return have == to_decimal(target)
    return (_text(cell.value) or "").casefold() == target.casefold()


def declared_blank(binding: str | None, cell: Cell | None, rec: Rec | None = None
                   ) -> Blank | None:
    """The declared blank (``BLANKS``) ``cell`` of a record of ``binding`` holds, or None:
    the cell's value is that source's default for a field nobody filled. A rule with a
    condition (``Blank.when``) holds only when ``rec``, the cell's record, states it."""
    if cell is None or not binding:
        return None
    rules = _BY_FIELD.get(cell.field_path)
    if not rules:
        return None
    for rule in rules:
        if not _of_binding(rule, binding):
            continue
        if rule.when and not all(_states(rec, p, v) for p, v in rule.when):
            continue
        value = to_decimal(cell.num if cell.num is not None else cell.value)
        if value is not None and any(value == Decimal(v) for v in rule.values):
            return rule
    return None


# --------------------------------------------------------------------------- C7 marks

def union_marks(*marks: str | None) -> str | None:
    """The one marking set of a value read from cells holding ``marks`` (each a JSON list of
    markings, ``Cell.marks``): every marking any input holds, written as the store writes a
    marking set (sorted, ``["finance","pii"]``: ``ontology.store_ddl.MARKING_SETS``, what a
    reader holds), so a reader holding every input's markings holds it and no other does.
    None when no input is marked."""
    held: set[str] = set()
    for text in marks:
        if text in (None, "", "[]"):
            continue
        got = json.loads(text)
        held.update(got if isinstance(got, list) else [got])
    if not held:
        return None
    return "[" + ",".join(json.dumps(m) for m in sorted(held)) + "]"


# --------------------------------------------------------------------------- C1 grain

GRAIN_KIND = "grain"
# one row per source record (the row's own record handle, the ``handle`` column every view
# carries): a line, a scan or a document whose source numbers it in no column of the view
RECORD_GRAIN = ("handle",)


def grain_of(name: str, columns: Sequence[str], grain: Sequence[str] | None
             ) -> tuple[str, ...]:
    """The declared grain of view ``name`` (columns of it, or ``handle``); a view declaring
    none, or naming a column it has not, is refused (contract C1)."""
    if not grain:
        raise ValueError(f"view {name}: a record view declares its grain (grain=(<the "
                         "columns one row is complete and unique on>,), or RECORD_GRAIN)")
    bad = [c for c in grain if c not in columns and c != "handle"]
    if bad or len(set(grain)) != len(grain):
        raise ValueError(f"view {name}: grain {tuple(grain)} names {bad or 'a column twice'}")
    return tuple(grain)


def grain_column(grain: Sequence[str]) -> str:
    """The name the grain's reading has in ``column_health`` (no column is named so)."""
    return "(grain) " + ", ".join(grain)


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# {view: {grain part: why its NULL is a value of the key, not a missing part}}: such a part
# never makes a row incomplete and two rows NULL in it hold the same key (``grain_sql``)
GRAIN_NULLABLE: dict[str, dict[str, str]] = {
    "stock_monthly": {
        "supplier_handle": "a whole item's month count (per_supplier_item false) is of no "
                           "supplier; a supplier item's names its supplier",
        "supplier_item_number": "a whole item's count has no supplier item, and a supplier "
                                "item may state no number of its own"},
    "formulations": {"version_number": "a FileMaker formula stating no id number is named by "
                                       "its formula number alone"},
    "rd_samples": {"version_number": "a FileMaker formula stating no id number is named by "
                                     "its formula number alone"},
}

# {view: the source evidence that it holds rows its grain cannot tell apart}: they are real
# records of the source (or unmerged copies), kept and counted by the grain reading
SOURCE_DUPLICATES: dict[str, str] = {
    "customers": (
        "1 ERP customer_code is shared across 3 distinct customers with different names and "
        "independent order/invoice/AR activity live (12-07; 21 cross-system identical "
        "(code, name) pairs collapse via party_merge same_code_and_name); code equality alone "
        "is not identity, so active distinct customers stay separate rows"),
    "bin_stock": (
        "FileMaker holds some lot in one bin on two location-product records (259 (bin, lot) "
        "keys on 555 rows, 12-07); the records differ only in their FileMaker id (no status, "
        "type or date tells them apart), their quantities differ on 41 keys and all but one "
        "is 0 on 31: FileMaker's own duplicates, each a row"),
    "selling_prices": (
        "the Portal holds 23 duplicate (item_code, price_list, pricing_unit, currency) groups "
        "on 46 rows live (12-07): 22 complete-key groups (44 rows) with the same item, price "
        "list, pricing unit, currency, price and copy day (duplicate Portal copies of Sage's "
        "price list), plus 1 real price-conflict group (2 rows of 5 missing item_code) holding "
        "two different prices; kept as rows, never collapsed"),
    "assembly_orders": (
        "4 order numbers are held by a FileMaker-only row and a Portal-only row with the same "
        "status, dates and quantities (8 rows, 12-07): copies of one order whose identity link "
        "did not settle (2 name different copies of the finished product); they wait on the "
        "identity decision, never a view rule"),
    "stock_monthly": (
        "a raw material's supplier items of one supplier that state no distinct item number "
        "(FileMaker's part number tells them apart, the supplier item carries none): about 760 "
        "(month, item, supplier, item number) keys on 1,680 rows (from the source, 12-07), "
        "and one whole-item count FileMaker holds three times"),
}


def grain_nullable(view: str, grain: Sequence[str]) -> tuple[str, ...]:
    """The parts of ``view``'s ``grain`` whose NULL is a value of the key (``GRAIN_NULLABLE``)."""
    declared = GRAIN_NULLABLE.get(view, {})
    return tuple(c for c in grain if c in declared)


def grain_sql(schema: str, table: str, grain: Sequence[str], nullable: Sequence[str] = ()
              ) -> str:
    """ONE statement over a built view table: (rows, rows with a NULL grain part other than a
    ``nullable`` one, distinct complete keys, keys held by more than one row, rows holding
    such a key). A ``nullable`` part's NULL is one value of the key (GROUP BY groups it)."""
    src = f"{schema}.{_q(table)}"
    cols = ", ".join(_q(c) for c in grain)
    complete = " AND ".join(f"{_q(c)} IS NOT NULL" for c in grain if c not in nullable) or "TRUE"
    return (f"WITH k AS (SELECT count(*) AS n FROM {src} WHERE {complete} GROUP BY {cols}) "
            f"SELECT (SELECT count(*) FROM {src}), (SELECT count(*) FROM {src} WHERE NOT "
            f"({complete})), (SELECT count(*) FROM k), (SELECT count(*) FROM k WHERE n > 1), "
            "(SELECT coalesce(sum(n), 0)::bigint FROM k WHERE n > 1)")


def grain_reading(rows: int, nulls: int, keys: int, dup_keys: int, dup_rows: int,
                  declared: str | None = None) -> dict[str, Any]:
    """A grain's health as ``column_health`` stores it: ``fill`` the share of rows with a
    complete key, ``distinct_n`` the distinct complete keys, ``cut_share`` the share of rows
    missing a key part, ``top_share`` the share of keyed rows whose key another row holds
    (both 0: the grain holds); ``top_values`` the counts (no business value) and, when the
    view declares the source holds rows its grain cannot tell apart, that evidence
    (``SOURCE_DUPLICATES``)."""
    keyed = rows - nulls
    top: dict[str, Any] = {"rows": rows, "null_key_rows": nulls, "keys": keys,
                           "duplicate_keys": dup_keys, "duplicate_rows": dup_rows}
    if declared:
        top["source_duplicates"] = declared
    return {"fill": (keyed / rows) if rows else None, "distinct_n": keys,
            "cut_share": (nulls / rows) if rows else None,
            "top_share": (dup_rows / keyed) if keyed else None, "top_values": top}


# --------------------------------------------------------------------------- C5 stated

STATED = "stated"


def _pop_col_meta(row: Any, col: str) -> None:
    row.cites.pop(col, None)
    row.col_marks.pop(col, None)
    for attr in ("col_reads", "col_link_marks", "col_names"):
        bag = getattr(row, attr, None)
        if bag is not None:
            bag.pop(col, None)


def clear_money(row: Any, col: str) -> None:
    """Clear a money column together with its paired ``<col>_currency``, cites, marks and
    column-level provenance: an amount set to NULL never leaves an orphan currency behind
    (contract C4/C5)."""
    cur = f"{col}_currency"
    row.values[col] = None
    _pop_col_meta(row, col)
    if cur in row.values:
        row.values[cur] = None
    _pop_col_meta(row, cur)


def stated_rows(name: str, fn: Callable, stated: Sequence[tuple[str, Sequence[str]]]
                ) -> Callable:
    """``fn``'s rows, none saying ``stated`` in a basis column of ``stated`` while a value
    column it vouches for is NULL: such a row's basis is emptied (it states nothing) and the
    count said in the log, never served as a stated value."""
    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        emptied = 0
        for row in fn(rd, as_of):
            for basis, cols in stated:
                if row.values.get(basis) == STATED and any(
                        row.values.get(c) is None for c in cols):
                    row.values[basis] = None
                    row.cites.pop(basis, None)
                    emptied += 1
            yield row
        if emptied:
            logging.getLogger(__name__).warning(
                "%s: %d rows said stated beside a NULL value (basis emptied)", name, emptied)
    return rows


def paired_currency_rows(name: str, fn: Callable, money_cols: Sequence[str]) -> Callable:
    """``fn``'s rows, none carrying a ``<col>_currency`` beside a NULL money column ``col``:
    an orphan currency is cleared together with its cite and column marks and the count
    logged, so NULLing any money column always clears its currency by construction."""
    pairs = tuple((col, f"{col}_currency") for col in money_cols)

    @functools.wraps(fn)
    def rows(rd: Any, as_of: dt.date) -> Iterator[Row]:
        cleared = 0
        for row in fn(rd, as_of):
            for col, cur in pairs:
                if row.values.get(col) is None and row.values.get(cur) is not None:
                    row.values[cur] = None
                    _pop_col_meta(row, cur)
                    cleared += 1
            yield row
        if cleared:
            logging.getLogger(__name__).warning(
                "%s: %d orphan currency cells cleared beside NULL amounts", name, cleared)
    return rows


def contract_rows(name: str, fn: Callable,
                  stated: Sequence[tuple[str, Sequence[str]]] = (),
                  money_cols: Sequence[str] = ()) -> Callable:
    """Compose the row-level contract wrappers (``paired_currency_rows`` inside
    ``stated_rows``, so any ``stated`` rule checking a currency column sees the cleared
    NULL)."""
    out = fn
    if money_cols:
        out = paired_currency_rows(name, out, money_cols)
    if stated:
        out = stated_rows(name, out, stated)
    return out


# --------------------------------------------------------------------------- conversions

# Business Central's OData escapes a character an XML name cannot hold as ``_xHHHH_``
# (a blank option value is ``_x0020_``, "Sales_x0020_Shipment"): decoded, never shown
_XML_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")


# A float's not-a-number written out as text: what the Portal's ETL stores for a FileMaker
# number field nobody filled (app_formulation ph_value/viscosity/appearance hold it on 2,454
# of 6,440 rows and no other value). It is no value, in every view and column.
MISSING_TEXT = frozenset({"NaN"})


def _text(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw)
    if "_x" in text:
        text = _XML_ESCAPE.sub(lambda m: chr(int(m[1], 16)), text)
    text = text.strip()
    return text if text and text not in MISSING_TEXT else None


def to_decimal(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(str(raw).strip().replace(",", ""))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def cents(amount: Decimal) -> Decimal:
    """A derived amount (a sum of quantity x price lines) to the cent, half up."""
    from decimal import ROUND_HALF_UP
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


_YMD = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def to_date(raw: Any) -> dt.date | None:
    """An ISO date or timestamp (its US Eastern day when zoned), or a Sage YYYYMMDD; a
    declared date blank (``DATE_BLANKS``: Sage's ``0``) is no date."""
    text = _text(raw)
    if not text or text in DATE_BLANKS:
        return None
    m = _YMD.match(text) or None
    try:
        got: dt.date | None = None
        if m:
            got = dt.date(int(m[1]), int(m[2]), int(m[3]))
        elif _ISO.match(text):
            if len(text) > 10 and (text.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", text)):
                from zoneinfo import ZoneInfo
                stamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
                got = stamp.astimezone(ZoneInfo(BUSINESS_TZ)).date()
            else:
                m2 = _ISO.match(text)
                got = dt.date(int(m2[1]), int(m2[2]), int(m2[3]))
        if got is not None and 1900 <= got.year <= 2100:
            return got
    except ValueError:
        return None
    return None


_CUR = re.compile(r"^[A-Z]{3}$")


def to_currency(raw: Any) -> str | None:
    text = (_text(raw) or "").upper()
    return text if _CUR.match(text) else None


def money(row: Row, column: str, cell: Cell | None, rec: Rec | None,
          currency: tuple[Cell | None, Rec | None] | None = None) -> None:
    """A money column and its ``<column>_currency``: the cell's own currency, else the
    record's currency cell; no currency known leaves the amount out (never mixed). A cell
    holding its source's declared blank (``declared_blank``: BC's 0 credit limit) is no
    amount: both columns NULL, never the default."""
    if rec is not None and declared_blank(rec.binding, cell, rec) is not None:
        cell = None
    amount = to_decimal(cell.num if cell is not None and cell.num is not None
                        else (cell.value if cell is not None else None))
    code = to_currency(cell.currency) if cell is not None else None
    if code is None and rec is not None:
        code = stated_currency(rec.binding, cell)
    cur_cell, cur_rec = currency if currency is not None else (None, None)
    if code is None and cur_cell is not None:
        code = to_currency(cur_cell.value) or to_currency(cur_cell.currency)
    if amount is None or code is None:
        row.read(None, column)
        row.read(None, column + "_currency")
        return
    row.read(cell, column, amount, rec=rec)
    if cell.currency is None and cur_cell is not None:
        row.read(cur_cell, column + "_currency", code, rec=cur_rec)
    else:
        row.read(cell, column + "_currency", code, rec=rec)


