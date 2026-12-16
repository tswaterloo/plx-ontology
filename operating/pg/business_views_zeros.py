"""C5, unknown is NULL, made visible per column: which number columns of the business views are
often 0 and what each 0 means, declared, measured and gated, so a source's unset default never
waits for a census to be found.

* A **zero reading** of every number column (money and measured quantities; an integer count is
  a count) is kept after each build in ``column_health`` (kind ``zero``, row ``(zero)
  <column>``): ``fill`` the share of the rows stating a value that state 0, ``top_share`` the
  largest such share of one source system where the view mixes systems (``source_systems``), so
  a system writing its default stands out beside another's real zeros; ``top_values`` the
  counts per system and the column's decision.
* A column is **zero-prone** when its reading reaches ``ZERO_SHARE``. ``ZERO_PRONE`` is the
  registry's mark: the columns a live reading found so, with the counts it found (rows at 0,
  rows stating a value). Every marked column has a decision in ``ZEROS``:

  - ``BLANK``: the source's own signal says the 0 is its unset default, with the evidence
    (the ``UNSET_READINGS`` it names, ``business_views_contract``). The 0 is KEPT as stated
    and never blanked: the reader judges from this evidence whether it means "unknown";
  - ``REAL``: the 0 is a value (a paid balance, a lot that left its bin), with the evidence;
  - ``AMBIGUOUS``: not decidable from the data at hand, with the counts; never guessed blank.

  The view-contract test fails a marked column without a valid decision (``gaps``), offline.
  On live data the ops check ``zero_defaults`` (``column_health.alarm_checks``) breaches for a
  column reading at or above ``ZERO_SHARE`` that has no decision: the new zero column is found
  by the next build, never by a census.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from operating.pg.business_views_contract import (AMOUNT, UNSET_READINGS, COST, CREDIT_LIMIT, PRICE,
                                                  QUANTITY, Blank)

ZERO_KIND = "zero"
ZERO_SHARE = 0.10   # a column whose value rows are 0 on this share or more is zero-prone
ZERO_DRIFT = 0.10   # an ambiguous column's zero share moving more than this from declared alarms
BLANK, REAL, AMBIGUOUS = "blank", "real", "ambiguous"
DECISIONS = (BLANK, REAL, AMBIGUOUS)
MIN_WHY = 40        # evidence is a sentence with its counts, never a word
NUMBER_KINDS = frozenset({"money", "numeric", "double precision", "real"})


@dataclass(frozen=True)
class Zero:
    """What a 0 in a column means: ``decision`` (``DECISIONS``), the ``evidence`` (counts and
    the source's signal) and, for ``BLANK``, the ``UNSET_READINGS`` that state the evidence (never applied)."""
    decision: str
    evidence: str
    rules: tuple[Blank, ...] = ()


def _rule(binding: str, kind: str) -> Blank:
    """The ``BLANKS`` rule of ``binding`` and field ``kind`` (one each, by the contract)."""
    return next(b for b in UNSET_READINGS if b.binding == binding and b.kind == kind)


def _blank(evidence: str, *rules: tuple[str, str]) -> Zero:
    return Zero(BLANK, evidence, tuple(_rule(b, k) for b, k in rules))


def _all(spec: Zero, *columns: str) -> dict[str, Zero]:
    return {c: spec for c in columns}


# {view: {column: (rows stating 0, rows stating a value)}}: the live reading of 2026-12-07
# (release 16cace497e44) of every number column at or above ZERO_SHARE: the registry's mark
ZERO_PRONE: dict[str, dict[str, tuple[int, int]]] = {
    "customers": {"credit_limit": (3038, 3038)},
    # 12-15 live reading: the tax stated on 2,721 documents (Sage AR credit notes and
    # invoices, BC invoices), 1,650 of them 0
    "sales_invoices": {"tax": (1650, 2721), "remaining": (81168, 81902)},
    "sales_invoice_lines": {"quantity": (70047, 242595), "unit_cost": (76230, 242548),
                            "unit_price": (70589, 242595), "cost": (21991, 166125),
                            "revenue": (56540, 244521), "margin": (22156, 166125)},
    "sales_order_lines": {"ordered_quantity": (38331, 218864),
                          "shipped_quantity": (47212, 216350),
                          "outstanding_quantity": (210982, 215916),
                          "unit_price": (68190, 217898), "line_amount": (30608, 179624),
                          "shipped_amount": (74819, 216350)},
    "products": {"unit_price": (11523, 16157), "on_hand": (2531, 6152),
                 "supply_cost_per_kg": (744, 1020)},
    "stock": {"on_hand": (2531, 6152)},
    "supplier_invoices": {"amount_due": (73350, 73670)},
    "receivable_documents": {"amount_due": (122035, 123074)},
    "assembly_orders": {"expected_quantity": (3903, 11533),
                        # 12-15 live reading of each system's own statement (c3f67fdddf)
                        "filemaker_expected_quantity": (3491, 11117),
                        "portal_expected_quantity": (3776, 11134)},
    "lots": {"remaining_quantity": (3927, 7055)},
    "quotes": {"total": (5, 6)},
    "batch_materials": {"variance": (81711, 106542)},
    "finished_products": {"min_inventory": (1258, 1329)},
    "projects": {"moq": (12, 20), "case_quantity": (7, 15), "target_price": (10, 20)},
    "bin_stock": {"quantity": (5600, 9993)},
    "stock_history": {"on_hand_change": (72355, 639141),
                      "on_hand_change_stock_unit": (38517, 312599), "adjusted": (8054, 56574)},
    "stock_monthly": {"on_hand": (121358, 435041), "free": (118501, 425309),
                      "expired": (195621, 226697), "on_order": (357928, 372491),
                      "committed": (143619, 201574), "allocated": (157807, 230662)},
    "lot_stock": {"on_hand": (7051, 13932), "available": (7397, 13932),
                  "reserved": (13523, 13932)},
    "item_stock_by_location": {"on_hand": (1346, 2301), "on_order": (2264, 2301),
                               "on_sales_orders": (1943, 2301), "committed": (2301, 2301),
                               "standard_unit_cost": (2288, 2301),
                               "recent_unit_cost": (955, 2301), "last_unit_cost": (1876, 2301),
                               "total_cost": (1619, 2301)},
    "sales_history": {"quantity_sold": (30731, 204680), "sales": (56712, 204680),
                      "cost_of_sales": (59346, 204680), "returns": (203396, 204680),
                      "discount": (203452, 204680)},
    "purchase_invoices": {"tax": (4084, 5313)},
    "purchase_order_lines": {"ordered_quantity": (6732, 27906),
                             "received_quantity": (7433, 26277),
                             "invoiced_quantity": (1751, 1755), "unit_price": (5232, 15996),
                             "line_total": (5889, 15996),
                             # 12-14 live reading (release 6c6c32dd5f36): Sage alone states it
                             "outstanding": (10928, 11077)},
    "purchase_orders": {"outstanding": (5255, 5333),
                        # 12-15 live reading of each system's own statement (c3f67fdddf)
                        "bc_tax": (488, 488), "sage_tax": (5275, 5334),
                        "filemaker_tax": (631, 5059), "portal_tax": (1638, 6066),
                        "portal_subtotal": (1261, 6066), "portal_total": (1222, 6066),
                        "sage_total": (5256, 5334), "total": (6476, 11763),
                        "subtotal": (1259, 6431), "tax": (7334, 11775)},
}

_PAID = Zero(REAL, "an open balance after payments and credits: 0 is a settled document (the "
                   "source's own balance field, not an unset one: it is set on every row and 0 "
                   "only once the document is settled)")
_UNPROBED = ("not settled from the data at hand: no second source signal was compared for "
             "this column's 0 (the counts are ZERO_PRONE's)")
_FM_BALANCE = Zero(REAL, "FileMaker's month-end balance is a calculation (amtonhand_c, amtfree_c) "
                         "over received, used and adjusted stock; the items whose latest count "
                         "is 0 (2,065 in biz.stock 12-07) were above 0 in an earlier month on "
                         "1,319 and moved stock on 1,568: a 0 is a counted balance of nothing. "
                         "Sage's 353 and the Portal's 113 zero items are their own stock "
                         "records' figures, not settled apart")

# {view: {column: what its 0 means}}: a decision for every ZERO_PRONE column
ZEROS: dict[str, dict[str, Zero]] = {
    "customers": {"credit_limit": _blank(
        "BC's 0 credit limit states no limit (all 3,038 BC customers state 0, 12-06)",
        ("bc.customers", CREDIT_LIMIT))},
    "products": {
        "unit_price": _blank("BC's item card price 0 is a card nobody priced (11,523 of "
                             "16,157 at 0, 12-07)", ("bc.items", PRICE)),
        "on_hand": Zero(REAL, "the item's stock figure (stock.on_hand): " + _FM_BALANCE.evidence),
        "supply_cost_per_kg": Zero(AMBIGUOUS, _UNPROBED)},
    "stock": {"on_hand": _FM_BALANCE},
    "sales_invoices": {"remaining": _PAID, "tax": Zero(
        AMBIGUOUS, "the tax a Sage AR document or BC invoice states; no other system states "
                   "it. 1,650 of 2,721 state 0 (12-15): Sage credit notes 760 of 880 in USD "
                   "and 204 of 1,060 in CAD, Sage invoices 212 of 213 in USD and 436 of 527 "
                   "in CAD, BC invoices 38 of 41. A USD export bears no Canadian tax, but no "
                   "field says per document whether a 0 is zero-rated or not computed")},
    "receivable_documents": {"amount_due": _PAID},
    "supplier_invoices": {"amount_due": _PAID},
    "sales_invoice_lines": {
        "unit_cost": _blank("Sage OE's invoice line unit cost 0 is no cost known (76,248 of "
                            "242,579 lines, 12-06)", ("portal.sage_oe_invoice_detail", COST)),
        **_all(Zero(AMBIGUOUS, "an invoice line's 0 billed quantity, price or revenue is a "
                               "no-charge line or a miscellaneous line that bills no item; the "
                               "two are not told apart per line here (24,024 shipped order "
                               "lines at 0 were invoiced at 0, 12-07)"),
               "quantity", "unit_price", "revenue", "cost", "margin")},
    "sales_order_lines": {
        "unit_price": _blank(
            "Sage's miscellaneous-charge lines (line type 2: 36,323 at 0 with no item) are "
            "blank; an item line's 0 stays: of 27,441 shipped and invoiced Sage item lines at 0, "
            "24,024 were invoiced at 0 and 3,417 at a price (12-07); the Portal's 1,078 and "
            "BC's 32 zero-price lines are not settled", ("portal.sage_oe_order_detail", PRICE)),
        "outstanding_quantity": Zero(REAL, "the quantity still to ship as the source states it: "
                                           "0 once the line shipped or the order closed (214,241 "
                                           "of the 215,916 Sage lines are on closed orders, "
                                           "12-07)"),
        "shipped_amount": Zero(REAL, "computed: shipped_quantity x unit_price less the discount, "
                                     "0 when nothing shipped by its own definition"),
        "ordered_quantity": _blank(
            "Sage's miscellaneous-charge lines (line type 2: 36,323 at 0 with no item) are "
            "blank; an item line's 0 stays (1,336 Sage item lines and 40 Portal lines, 12-07)",
            ("portal.sage_oe_order_detail", QUANTITY)),
        "shipped_quantity": _blank(
            "Sage's miscellaneous-charge lines (line type 2: 36,323 at 0 with no item) are "
            "blank; an item line's 0 stays (unshipped item lines, 12-07)",
            ("portal.sage_oe_order_detail", QUANTITY)),
        "line_amount": Zero(AMBIGUOUS, "30,608 of 179,624 priced item lines state 0 line amount "
                                       "(mostly no-charge item lines; 24,024 of 27,441 shipped "
                                       "and invoiced ones were invoiced at 0, 12-07)")},
    "assembly_orders": {"expected_quantity": _blank(
        "every order scheduled from 2025-01-01 onward states 0 (3,195 of 3,195, kept as stated, evidence only: "
        "scheduled_date >= 2025-01-01); earlier orders routinely stated positive yields "
        "(7,630 positive vs 607 zero before 2025, kept; 12-07)",
        ("portal.fm_assembly_order", QUANTITY), ("portal.app_manufacturing_order", QUANTITY)),
        # each system's own statement: the same default, measured per system (12-15)
        "filemaker_expected_quantity": _blank(
            "FileMaker's own expected quantity: every order scheduled from 2025-01-01 states 0 "
            "(2,659 of 2,659, none above 0) and 225 with no scheduled date state 0; before "
            "2025 7,626 state a positive yield and 607 state 0, which stay (12-15)",
            ("portal.fm_assembly_order", QUANTITY)),
        "portal_expected_quantity": _blank(
            "the Portal's own expected yield: every order scheduled from 2025-01-01 states 0 "
            "(3,084 of 3,084, none above 0) and 121 with no scheduled date state 0; before "
            "2025 7,358 state a positive yield and 571 state 0, which stay (12-15)",
            ("portal.app_manufacturing_order", QUANTITY))},
    "quotes": {"total": _blank("all 5 Portal quotes are drafts stating a total of 0 (12-07)",
                               ("portal.app_quote", AMOUNT))},
    "projects": {
        "moq": _blank("0 only on 2026 briefs stating no other figure above 0 (12 of 20, 12-07)",
                      ("gen.public.project", QUANTITY)),
        "case_quantity": _blank("0 only on briefs whose MOQ is 0 (7 of 15, 12-07)",
                                ("gen.public.project", QUANTITY)),
        "target_price": _blank("0 on 9 of 10 zero-price briefs whose MOQ is 0 (kept as stated when "
                               "moq = 0; 1 project with no MOQ stays beside 4 positive ones, "
                               "12-07)", ("gen.public.project", PRICE))},
    "bin_stock": {"quantity": Zero(REAL, "a lot that left its bin: of the 5,600 bin rows at 0, "
                                         "5,597 have scans netting to 0 in that bin (put away, "
                                         "then picked), 3 net above 0; FileMaker states no "
                                         "where-summary on any of them (12-07)")},
    "stock_monthly": {
        "on_order": _blank("receipts follow a 0 on order: 12,077 of 12,810 receiving months of "
                           "whole items, 5,181 of 7,099 of supplier items (12-07)",
                           ("gen.public.inventory_", QUANTITY),
                           ("gen.public.packaging_inventory", QUANTITY)),
        "on_hand": _FM_BALANCE, "free": _FM_BALANCE,
        **_all(Zero(AMBIGUOUS, _UNPROBED), "expired", "committed", "allocated")},
    "item_stock_by_location": {
        "standard_unit_cost": _blank("Sage's standard cost 0 on 2,288 of 2,301 item locations "
                                     "(12-07) is no standard set",
                                     ("gen.sage.ic_item_location", COST)),
        "committed": _blank("Sage's committed quantity is 0 on all 2,301 item locations, a "
                            "field never filled (12-07)", ("gen.sage.ic_item_location", QUANTITY)),
        **_all(Zero(AMBIGUOUS, _UNPROBED), "on_hand", "on_order", "on_sales_orders",
               "recent_unit_cost", "last_unit_cost", "total_cost")},
    "batch_materials": {"variance": Zero(REAL, "computed: actual minus planned quantity, 0 when "
                                               "the batch used what its plan said (81,711 of "
                                               "106,542, 12-07)")},
    "lots": {"remaining_quantity": Zero(AMBIGUOUS, _UNPROBED)},
    "finished_products": {"min_inventory": Zero(AMBIGUOUS, _UNPROBED)},
    "stock_history": _all(Zero(AMBIGUOUS, _UNPROBED), "on_hand_change",
                          "on_hand_change_stock_unit", "adjusted"),
    "lot_stock": _all(Zero(AMBIGUOUS, _UNPROBED), "on_hand", "available", "reserved"),
    "sales_history": _all(Zero(AMBIGUOUS, _UNPROBED), "quantity_sold", "sales",
                          "cost_of_sales", "returns", "discount"),
    "purchase_invoices": {"tax": Zero(AMBIGUOUS, _UNPROBED)},
    "purchase_order_lines": {
        **_all(_blank("a Portal line stating 0 ordered with 0 or absent received and invoiced "
                      "states its price and total 0 as its unfilled default (3,906 of 3,918 "
                      "ordered-0 Portal 'stated' lines, 12-07; 12 with received qty and other "
                      "zero prices stay)",
                      ("portal.app_purchase_order_line", PRICE)), "unit_price", "line_total"),
        **_all(Zero(AMBIGUOUS, _UNPROBED), "ordered_quantity", "received_quantity",
               "invoiced_quantity"),
        "outstanding": Zero(REAL, "Sage's own amount still outstanding on the line: 0 once its "
                                  "order is complete (Sage iscomplete 1, a flag of its own): "
                                  "10,914 of the 10,915 lines on complete orders state 0 (10,293 "
                                  "fully received, 621 closed with a remainder never received) "
                                  "and 148 of the 162 lines on orders not complete state an "
                                  "amount (12-14)")},
    "purchase_orders": {
        "outstanding": Zero(REAL, "Sage's document total still outstanding with tax: 0 once the "
                                  "order is complete (Sage iscomplete 1, a flag of its own): all "
                                  "5,255 complete Sage orders state 0 and all 78 not complete "
                                  "state an amount; no other system states it (12-14)"),
        # each system's own statement of the order's money (c3f67fdddf), measured 12-15
        "bc_tax": Zero(REAL, "Business Central's own computed tax: all 488 BC orders state 0 "
                             "and on every one the total including tax equals the amount "
                             "before tax (416 Draft, 72 Open; 471 of them priced), so 0 is "
                             "the tax BC computed on the order, not a field left empty"),
        "sage_tax": Zero(REAL, "Sage's tax on the amount still outstanding: all 5,256 "
                               "complete orders (iscomplete 1, a flag of its own) state 0 with "
                               "an outstanding total of 0; of the 78 not complete 59 state "
                               "tax and 19 state 0 beside an outstanding amount (12-15)"),
        "filemaker_tax": Zero(AMBIGUOUS, "631 of 5,059 FileMaker orders state 0 tax: 252 "
                                         "state a subtotal of 0 too (an empty order), 377 a "
                                         "priced subtotal, 293 of them in USD (a foreign "
                                         "supplier's untaxed order) and 84 in CAD; no field "
                                         "says per order whether a 0 is untaxed (12-15)"),
        "portal_tax": Zero(AMBIGUOUS, "1,638 of 6,066 Portal orders state 0 tax: 1,261 state "
                                      "a subtotal of 0 too (see portal_subtotal) and 377 a "
                                      "priced subtotal, the FileMaker orders' 377 untaxed "
                                      "ones (12-15)"),
        **_all(Zero(AMBIGUOUS, "the Portal's own order amount: 1,261 of 6,066 Portal orders "
                               "state a subtotal of 0 (1,222 a total of 0 too). About half "
                               "are empty: 594 Draft or Cancel orders with no priced line "
                               "(34 more of other statuses). 633 carry lines stating an amount (620 of them "
                               "FileMaker orders whose FileMaker copy states no subtotal), "
                               "so there the 0 is the Portal's unfilled header. Which applies "
                               "is read per order from its lines, not from this column "
                               "(12-15)"), "portal_subtotal", "portal_total"),
        "sage_total": Zero(REAL, "Sage's document total still outstanding with tax "
                                 "(doctotal): all 5,256 complete orders (iscomplete 1) state "
                                 "0 and all 78 not complete state an amount (12-15)"),
        # the figure shown where the copies agree (else value_disputes): its zeros are the
        # copies' own, so each mixes what those mean
        "total": Zero(AMBIGUOUS, "the copies' agreed total: on the 5,334 Sage-only orders it is "
                                 "Sage's amount still outstanding, 0 on the 5,256 complete "
                                 "ones (sage_total); on the other orders 1,220 state 0, 627 of "
                                 "them with lines stating an amount (an unfilled header) and "
                                 "593 with no priced line (12-15)"),
        "subtotal": Zero(AMBIGUOUS, "the copies' agreed amount before tax (Sage states none): "
                                    "1,259 of 6,431 state 0, 628 with lines stating an amount "
                                    "(an unfilled header) and 631 with no priced line (12-15)"),
        "tax": Zero(AMBIGUOUS, "the copies' agreed tax: 5,275 Sage-only orders state Sage's tax "
                               "on the outstanding amount (0 once complete, sage_tax); on the "
                               "other orders 788 state 0 beside a priced subtotal (359 in USD, "
                               "a foreign supplier's) and 1,271 beside a subtotal of 0 or none "
                               "(12-15)")},
}


def valid(z: Zero | None) -> bool:
    """A decision the gate accepts: a known decision, evidence of a sentence, and a ``BLANK``
    naming at least one reading ``UNSET_READINGS`` holds."""
    return (z is not None and z.decision in DECISIONS and len(z.evidence) >= MIN_WHY
            and (z.decision != BLANK or (bool(z.rules) and all(r in UNSET_READINGS for r in z.rules))))


def decision(view: str, column: str) -> Zero | None:
    """The valid decision ``ZEROS`` holds for ``column`` of ``view``, or None."""
    got = ZEROS.get(view, {}).get(column)
    return got if valid(got) else None


def share(zeros: int | None, filled: int | None) -> float | None:
    return (zeros / filled) if filled and zeros is not None else None


def prone(view: str, column: str) -> bool:
    """Whether the registry marks ``column`` of ``view`` zero-prone (``ZERO_PRONE``)."""
    got = ZERO_PRONE.get(view, {}).get(column)
    s = share(*got) if got else None
    return s is not None and s >= ZERO_SHARE


def gaps(views: Iterable[str] | None = None) -> list[tuple[str, str]]:
    """The zero-prone columns (of ``views``, else every marked view) with no valid decision."""
    names = ZERO_PRONE if views is None else views
    return [(v, c) for v in names for c in ZERO_PRONE.get(v, {})
            if prone(v, c) and decision(v, c) is None]


def number_columns(columns: Sequence[tuple[str, str]]) -> list[str]:
    """The number columns a zero is read of: money and measured quantities (``columns`` as
    (name, registry kind or database type); an integer count is a count, never a default)."""
    return [n for n, k in columns if k in NUMBER_KINDS]


def zero_column(column: str) -> str:
    """The name a column's zero reading has in ``column_health`` (no column is named so)."""
    return "(zero) " + column


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def zeros_sql(schema: str, view: str, columns: Sequence[str], by_system: bool) -> str:
    """ONE statement over a built view table: per source system when ``by_system`` (the
    view's ``source_systems``), the rows, then per column the rows stating it and those at 0."""
    parts = ["coalesce(source_systems::text, '')" if by_system else "''", "count(*)"]
    for c in columns:
        parts.append(f"count({_q(c)})")
        parts.append(f"count(*) FILTER (WHERE {_q(c)} = 0)")
    tail = " GROUP BY 1" if by_system else ""
    return f"SELECT {', '.join(parts)} FROM {schema}.{_q(view)}{tail}"


def declared_share(view: str, column: str) -> float | None:
    """The zero share ``ZERO_PRONE`` declared for ``column`` of ``view``, or None."""
    got = ZERO_PRONE.get(view, {}).get(column)
    return share(*got) if got else None


def drifted(view: str, column: str, zero_share: float | None) -> tuple[float, float] | None:
    """(live share, declared share) when ``column`` of ``view`` is declared ``AMBIGUOUS`` and
    its live zero share moved more than ``ZERO_DRIFT`` from its declared share, else None."""
    got = decision(view, column)
    base = declared_share(view, column)
    if got is None or got.decision != AMBIGUOUS or base is None or zero_share is None:
        return None
    return (zero_share, base) if abs(zero_share - base) > ZERO_DRIFT else None


def zero_reading(view: str, column: str,
                 groups: Mapping[str, tuple[int, int, int]]) -> dict[str, Any]:
    """A column's zero reading as ``column_health`` stores it, from {system: (rows, rows stating
    it, rows at 0)}: ``fill`` the zero share of the rows stating it, ``top_share`` the largest
    one system's zero share, ``distinct_n`` the rows at 0; ``top_values`` the counts, the
    decision and whether the column reads zero-prone with none or drifted from an ambiguous
    baseline (no business value)."""
    rows = sum(g[0] for g in groups.values())
    filled = sum(g[1] for g in groups.values())
    zeros = sum(g[2] for g in groups.values())
    shares = [share(g[2], g[1]) for g in groups.values() if g[1]]
    got = decision(view, column)
    overall = share(zeros, filled)
    return {"fill": overall, "distinct_n": zeros,
            "top_share": max(shares) if shares else None,
            "top_values": {"rows": rows, "filled": filled, "zeros": zeros,
                           "by_system": {s: list(g) for s, g in sorted(groups.items()) if s},
                           "decision": got.decision if got is not None else None,
                           "declared_share": declared_share(view, column),
                           "undeclared": undeclared(view, column, overall),
                           "drifted": drifted(view, column, overall) is not None}}


def undeclared(view: str, column: str, zero_share: float | None) -> bool:
    """A live reading at or above ``ZERO_SHARE`` for a column with no decision."""
    return (zero_share is not None and zero_share >= ZERO_SHARE
            and decision(view, column) is None)
