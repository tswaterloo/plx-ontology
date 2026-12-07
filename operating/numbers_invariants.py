"""Nightly invariants: the figures fixed at the root stay one definition on every surface.

Each rule reads one definition two ways (a surface against the measure's stored values, a view
against its own stated rule) and counts the rows or figures that break it. A rule is stated as
``count of of`` (``Ctx.disagreements``); ``numbers_check.run`` gives each its change since the
last night's run (``record_quality.track``) and ``ops_alarms_numbers.disagreement_worse``
alarms only a RISING share: a standing disagreement is information, a first run says nothing.
This is the one mechanism of the orders whose header and lines disagree, not a second one.

Generic over the registry and the views: no record, supplier or panel is named, every message
holds counts only, and every read is a bounded read-only statement on the standby (never the
``records`` table). A surface that cannot be read raises ``Unreadable`` (a number that could not
be checked, never a pass).

Groups (ids ``invariant.<group>``; each rule in plain words in ``docs/ops-alarms.md``):
late (the card, the sidebar, the list, its buckets and the measure), po_value, po_outstanding
(an order's outstanding figure against its lines', the source's own two statements), owed,
ar_open (our open receivables against Sage's own, per customer and currency), currency,
tiles (each measure tile, and each built-in tile's declared measure total, against ``biz.measure_values``) and lists (a list's filter that is a
measure against that measure).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping

from .numbers_check import ApiError, Ctx, MATCH, Result, Unreadable

LATE = "late_purchase_orders"
TILE_AUX = ("row_count", "unread_cells")   # a tile's own bookkeeping columns, no breakdown


def rule(ctx: Ctx, group: str, name: str, noun: str, count: int, of: int) -> Result:
    """Record one rule's count of ``of`` and say it as a result that always matches: whether the
    share rose is decided on the run's whole, against the last night, never here."""
    count, of = int(count or 0), int(of or 0)
    ctx.disagreements[f"{group}.{name}"] = {
        "noun": "case", "says": noun, "count": count, "of": of,
        "share_pct": round(100.0 * count / of, 1) if of else None}
    said = f"{count} of {of} {noun}" if of else f"{count} {noun}"
    return Result(f"invariant.{group}.{name}", f"Invariant {group}: {noun}", "", "count", MATCH,
                  page=count, truth=of, detail=said)


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        raise Unreadable(f"not a number: {str(value)[:40]!r}") from None


# ---- the measure's stored values (the one definition's rows) -----------------------------------

def stored(ctx: Ctx, measure_id: str, version: str, periods: Iterable[str] = ("now",)
           ) -> dict[tuple[str, str], tuple[Decimal, Decimal]]:
    """{(period, currency or unit): (rows counted, amount)} of a measure's whole values at its
    current definition: the rows of no dimension, every access class added (the owner reads
    them all). ``_per`` is the currency or unit a value is stated in; nothing is added across it."""
    rows = ctx.db.q(
        "/* numbers_check:measure_values */ SELECT period, coalesce(dims->>'_per', ''), "
        "sum(n), coalesce(sum(sum), 0) FROM biz.measure_values WHERE measure = %s AND "
        "version = %s AND dims - '_per' = '{}'::jsonb AND period = ANY(%s) GROUP BY 1, 2",
        (measure_id, version, list(periods)))
    return {(r[0], r[1]): (_dec(r[2]), _dec(r[3])) for r in rows}


def _count_now(ctx: Ctx, measure_id: str) -> int:
    from . import measures as ms
    held = stored(ctx, measure_id, ms.version(ms.measures()[measure_id]))
    if not held:
        raise Unreadable(f"the measure {measure_id} has no stored value at its current definition")
    return int(sum(n for n, _s in held.values()))


# ---- 1. late purchase orders --------------------------------------------------------------------

def late(ctx: Ctx):
    """The late card, the sidebar, the list's total, its buckets and the late measure state one
    count; the listed buckets add up to the listed total."""
    card = int(ctx.api.get("home")["needs_attention"]["late_total"])
    side = int(ctx.api.get("sidebar")["late_total"])
    page = ctx.api.get("late?offset=0&limit=1")
    total = int(page["total"])
    listed = sum(int(b["count"]) for b in page.get("buckets") or ()
                 if b.get("kind") == "listed")
    unplaced = sum(int(b["count"]) for b in page.get("buckets") or ()
                   if b.get("id") == "unplaced")
    measure = _count_now(ctx, LATE)
    yield rule(ctx, "late", "card_vs_list", "late orders the Home card and the list count apart",
               abs(card - total), total)
    yield rule(ctx, "late", "sidebar_vs_list",
               "late orders the sidebar and the list count apart", abs(side - total), total)
    yield rule(ctx, "late", "list_vs_measure",
               "late orders the list and the late measure count apart", abs(total - measure),
               measure)
    yield rule(ctx, "late", "buckets_vs_total",
               "late orders the listed buckets add up differently from the list's total",
               abs(listed - total), total)
    yield rule(ctx, "late", "unplaced", "late orders no date basis places", unplaced, total)


# ---- 2. purchase order value --------------------------------------------------------------------

def _agree() -> tuple[Decimal, Decimal]:
    from .pg import business_views  # noqa: F401 - its submodules import in this order
    from .pg.business_views_supply_pricing import TOTALS_AGREE
    return TOTALS_AGREE


def po_value(ctx: Ctx):
    """An order's one value (``total``) and its lines never state a price nothing checks: a
    migrated_unverified line carries none, an unpriced order has NULL (never 0), the basis says
    which source the total came from, and ``header_lines_differ`` says header against lines."""
    low, high = _agree()
    line = ctx.db.q(
        "/* numbers_check:po_value_lines */ SELECT count(*) FILTER (WHERE amount_basis = "
        "'migrated_unverified'), count(*) FILTER (WHERE amount_basis = 'migrated_unverified' "
        "AND (line_total IS NOT NULL OR unit_price IS NOT NULL)) FROM biz.purchase_order_lines")[0]
    po = ctx.db.q(
        "/* numbers_check:po_value */ SELECT count(total), count(*) FILTER (WHERE total <= 0), "
        "count(*), count(*) FILTER (WHERE "
        "(total IS NOT NULL AND total_basis IS NULL) OR "
        "(total IS NULL AND total_basis IN ('header', 'lines')) OR "
        "(total_basis = 'lines' AND (total IS DISTINCT FROM lines_total OR "
        "lines_basis IS DISTINCT FROM 'verified')) OR "
        "(total_basis = 'lines_unverified' AND (total IS NOT NULL OR "
        "lines_basis IS DISTINCT FROM 'unverified')) OR "
        "total_basis NOT IN ('header', 'lines', 'lines_unverified')), "
        "count(lines_total), count(*) FILTER (WHERE lines_total <= 0), "
        "count(*) FILTER (WHERE header_lines_differ IS DISTINCT FROM (CASE "
        "WHEN total IS NULL OR total <= 0 OR lines_total IS NULL OR lines_total <= 0 THEN NULL "
        "WHEN total_basis = 'lines' THEN false ELSE (lines_total_currency IS DISTINCT FROM "
        f"total_currency OR NOT ({low} * total <= lines_total AND lines_total <= {high} * total)) "
        "END)) FROM biz.purchase_orders")[0]
    priced, nonpositive, orders, basis, lines_stated, lines_zero, differ = po
    yield rule(ctx, "po_value", "unverified_line_priced",
               "migrated_unverified lines that state a unit price or line total", line[1], line[0])
    yield rule(ctx, "po_value", "total_not_positive",
               "orders with a total that is 0 or less (an unpriced order is NULL)", nonpositive,
               priced)
    yield rule(ctx, "po_value", "total_basis",
               "orders whose total_basis does not say where their total came from", basis, orders)
    yield rule(ctx, "po_value", "lines_total_zero",
               "orders whose lines sum to 0 (a line sum with no price is NULL)", lines_zero,
               lines_stated)
    yield rule(ctx, "po_value", "header_lines_differ",
               "orders whose header_lines_differ does not match their header and lines", differ,
               orders)


def po_outstanding(ctx: Ctx):
    """The source's own outstanding figure reconciled, row by row: an order whose system
    states one (``purchase_orders.outstanding``: Sage's) states it for each line too
    (``purchase_order_lines.outstanding``), and the lines add up to it in its currency; a line
    that states no price is never ``stated``. Its own group: its columns are read apart from
    the order value's, so neither hides the other."""
    lines = ctx.db.q(
        "/* numbers_check:po_stated_unpriced */ SELECT count(*), count(*) FILTER (WHERE "
        "amount_basis = 'stated' AND unit_price IS NULL AND line_total IS NULL) "
        "FROM biz.purchase_order_lines")[0]
    held = ctx.db.q(
        "/* numbers_check:po_outstanding */ SELECT count(*), count(*) FILTER (WHERE l.handle IS "
        "NULL OR l.stated <> l.n OR l.currencies <> 1 OR l.currency IS DISTINCT FROM "
        "o.outstanding_currency OR abs(o.outstanding - l.total) > 0.01) FROM biz.purchase_orders o "
        "LEFT JOIN (SELECT po_handle AS handle, count(*) AS n, count(outstanding) AS stated, "
        "count(DISTINCT outstanding_currency) AS currencies, min(outstanding_currency) AS currency, "
        "sum(outstanding) AS total FROM biz.purchase_order_lines GROUP BY po_handle) l "
        "ON l.handle = o.handle WHERE o.outstanding IS NOT NULL")[0]
    yield rule(ctx, "po_outstanding", "stated_line_unpriced",
               "lines whose amount_basis says stated with no unit price and no line total",
               lines[1], lines[0])
    yield rule(ctx, "po_outstanding", "header_vs_lines",
               "orders whose stated outstanding figure differs from their lines' (or whose lines "
               "state none)", held[1], held[0])


# ---- 3. still owed ------------------------------------------------------------------------------

def owed(ctx: Ctx):
    """A sales invoice's ``remaining`` (still owed): never above its total, never negative, and
    empty only where its Sage receivable is unknown (no single invoice document of its number
    and customer)."""
    row = ctx.db.q(
        "/* numbers_check:owed */ SELECT count(*), count(remaining), "
        "count(*) FILTER (WHERE remaining > total AND remaining_currency IS NOT DISTINCT FROM "
        "total_currency), count(*) FILTER (WHERE remaining < 0) FROM biz.sales_invoices")[0]
    empty = ctx.db.q(
        "/* numbers_check:owed_empty */ SELECT count(*), count(*) FILTER (WHERE (SELECT count(*) "
        "FROM biz.customer_balances b WHERE b.document_type = 'invoice' AND "
        "b.document_number = i.invoice_number AND b.customer_code = i.customer_code AND "
        "b.amount_due IS NOT NULL) = 1) FROM biz.sales_invoices i WHERE i.remaining IS NULL")[0]
    yield rule(ctx, "owed", "above_total", "invoices still owing more than their total",
               row[2], row[1])
    yield rule(ctx, "owed", "negative", "invoices still owing less than nothing", row[3], row[1])
    yield rule(ctx, "owed", "empty_with_receivable",
               "invoices with no amount still owed though their receivable is known",
               empty[1], empty[0])


def _delta(rows: Iterable[tuple[Any, ...]]) -> str:
    """``CAD +1.00, USD 0.00``: ours less Sage's per currency, signed, to the cent."""
    return ", ".join(f"{cur or 'no currency'} {_dec(delta):+.2f}" for cur, _n, _bad, delta
                     in sorted(rows, key=lambda r: str(r[0]))) or "no open receivables"


def _against_sage(ctx: Ctx, tag: str, ours: str, sage: str, group: str, name: str,
                  noun: str) -> Result:
    """One receivable reconciliation: per customer and currency, ``ours`` (a sum over a view
    of our open amounts, grouped to ``(code, currency, amount)``, blanks as '') against ``sage`` (the same
    over Sage's own open items); counts the customer-currency pairs that differ by more than a
    cent and states, per currency, our total less Sage's."""
    rows = ctx.db.q(
        f"/* numbers_check:{tag} */ WITH ours AS ({ours}), sage AS ({sage}) "
        "SELECT coalesce(o.cur, s.cur), count(*), count(*) FILTER (WHERE "
        "abs(coalesce(o.amount, 0) - coalesce(s.amount, 0)) > 0.01), "
        "coalesce(sum(o.amount), 0) - coalesce(sum(s.amount), 0) FROM ours o FULL JOIN sage s "
        "ON o.code = s.code AND o.cur = s.cur GROUP BY 1")
    result = rule(ctx, group, name, noun, sum(int(r[2]) for r in rows),
                  sum(int(r[1]) for r in rows))
    result.detail += f"; ours less Sage's: {_delta(rows)}"
    return result


def ar_open(ctx: Ctx):
    """Our open receivables against Sage's own open-item ledger (``receivable_documents``: one
    row per Sage AR document, its own amount due, test and pilot documents left out), per
    customer and currency. ``invoices_vs_ledger``: ``sales_invoices.remaining`` over the
    invoices (an invoice Sage holds open is a row, so the two agree). ``balances_vs_ledger``:
    ``customer_balances`` over every open document (credits and receipts included). Each counts
    the customer-currency pairs that differ by more than a cent, and says the delta per
    currency.

    What it can catch: a Sage open invoice that is no row (or a row dropped or left without
    its amount, an ambiguous key leaving ``remaining`` NULL), and a balance lost between the
    ledger and ``customer_balances``. What it cannot: a wrong amount Sage itself holds (both
    sides read the same Sage open-item records), and ``balances_vs_ledger`` is nearly circular
    (both views are built from the same records, so it catches only a view bug). Sage's
    customer master (ARCUS) states a balance of its own, but the customer records the store
    holds carry none of its balance fields: a true external check needs that field projected
    first (a schema and projection change, a ``[migration]``), then a third rule here."""
    real = "record_class = 'real'"
    ledger = ("SELECT coalesce(customer_code, '') AS code, coalesce(amount_due_currency, '') "
              f"AS cur, sum(amount_due) AS amount FROM biz.receivable_documents WHERE status = 'open' AND {real} "
              "AND amount_due IS NOT NULL %s GROUP BY 1, 2")
    yield _against_sage(
        ctx, "ar_invoices_vs_ledger",
        "SELECT coalesce(customer_code, '') AS code, coalesce(remaining_currency, '') AS cur, "
        "sum(remaining) AS amount FROM "
        f"biz.sales_invoices WHERE document_kind = 'invoice' AND {real} AND remaining <> 0 "
        "GROUP BY 1, 2", ledger % "AND document_type = 'invoice'", "ar_open", "invoices_vs_ledger",
        "customers whose open invoices differ from Sage's open ledger by more than a cent")
    yield _against_sage(
        ctx, "ar_balances_vs_ledger",
        "SELECT coalesce(customer_code, '') AS code, coalesce(amount_due_currency, '') AS cur, "
        f"sum(amount_due) AS amount FROM biz.customer_balances WHERE {real} AND amount_due IS NOT NULL GROUP BY 1, 2",
        ledger % "", "ar_open", "balances_vs_ledger",
        "customers whose open balance differs from Sage's open ledger by more than a cent")


# ---- 4. currency --------------------------------------------------------------------------------

def money_measures() -> dict[str, Mapping[str, Any]]:
    from . import measures as ms
    return {k: m for k, m in ms.measures().items() if m.get("unit") == "money"}


def states_currency(m: Mapping[str, Any]) -> bool:
    """A money measure groups by a currency column (``per``) or, as a hand statement, names one
    in its own grouping; one that does neither adds amounts of different currencies."""
    per = str(m.get("per") or "")
    return "currency" in per or (not per and "currency" in str(m.get("sql") or "").lower()
                                 and "group by" in str(m.get("sql") or "").lower())


def currency(ctx: Ctx):
    """No money measure adds across currencies: each states its currency column (static, over
    the catalogue) and no stored value row of one lacks its currency (runtime)."""
    money = money_measures()
    unstated = [k for k, m in money.items() if not states_currency(m)]
    held = ctx.db.q(
        "/* numbers_check:currency_rows */ SELECT count(*) FILTER (WHERE sum IS NOT NULL), "
        "count(*) FILTER (WHERE sum IS NOT NULL AND coalesce(dims->>'_per', '') = '') "
        "FROM biz.measure_values WHERE measure = ANY(%s)", (sorted(money),))[0]
    yield rule(ctx, "currency", "measure_unstated",
               "money measures that state no currency column", len(unstated), len(money))
    yield rule(ctx, "currency", "rows_across",
               "stored money values that add amounts across currencies", held[1], held[0])


# ---- 5. one definition across Home and Insights --------------------------------------------------

def _tile_points(body: Mapping[str, Any], per: str) -> dict[tuple[str, str], Any] | None:
    """The tile's value per (period, currency or unit); None when its columns hold a breakdown
    this read does not compare (a dimension, a day)."""
    cols = list(body["columns"])
    other = [c for c in cols if c not in ("value", "month", *TILE_AUX)]
    if "value" not in cols or other != ([per] if per else []):
        return None
    out: dict[tuple[str, str], Any] = {}
    for r in body["rows"]:
        d = dict(zip(cols, r))
        if d["value"] is None:
            continue
        period = f"month:{str(d['month'])[:7]}" if "month" in d else "now"
        out[(period, str(d[per]) if per else "")] = d["value"]
    return out


def comparable(m: Mapping[str, Any]) -> bool:
    """A measure whose tile is its stored whole value: a plain sum or count (never a rate, a
    custom breakdown or a point-in-time snapshot) over the stored rows."""
    from .pg.measure_values import parse_value
    if m.get("tile_by") or m.get("unit") == "percent" or m.get("point_in_time") or not m.get("value"):
        return False
    try:
        parse_value(m["value"])
    except ValueError:
        return False
    return True


def tiles(ctx: Ctx):
    """Every measure's Insights tile (the tiles Home's KPI cards are) against the stored values
    of the same measure and window: a differing point is a surface that is not the one
    definition. A tile that cannot be read is counted apart (said, never a match)."""
    from . import measures as ms
    from .numbers_check import differ, normal
    compared = wrong = unread = tried = 0
    for mid, m in sorted(ms.measures().items()):
        if not comparable(m):
            continue
        tried += 1
        try:
            body = ctx.api.get(f"insights/measure_{mid}")
            if body.get("not_measurable"):
                tried -= 1
                continue
            points = _tile_points(body, str(m.get("per") or ""))
            if points is None:
                tried -= 1
                continue
            held = stored(ctx, mid, ms.version(m), {p for p, _c in points} or {"now"})
        except (ApiError, Unreadable, KeyError, TypeError):
            unread += 1
            continue
        count = str(m["value"]).startswith("count")
        kind = "count" if count else "money"
        try:
            for (period, per), value in points.items():
                n, amount = held.get((period, per), (Decimal(0), Decimal(0)))
                wrong += bool(differ(normal(kind, value), normal(kind, n if count else amount)))
                compared += 1
        except Unreadable:
            unread += 1
    yield rule(ctx, "tiles", "value_vs_measure",
               "tile values that differ from the measure's stored values", wrong, compared)
    yield rule(ctx, "tiles", "unread", "measure tiles that could not be read or compared",
               unread, tried)
    yield from builtin_tiles(ctx)


def builtin_tiles(ctx: Ctx):
    """Every built-in tile that declares the measure it states (``insight_links``: its
    ``measure`` link) has that column's total, per currency or unit, equal the measure's stored
    value for the link's period. One mechanism for every declaring tile: none is named here."""
    from . import insight_links as links, measures as ms
    from .numbers_check import differ, normal
    compared = wrong = unread = tried = 0
    for tile_id, link in sorted(links.declared_links().items()):
        tried += 1
        try:
            m = ms.measures()[link["id"]]
            body = ctx.api.get(f"insights/{tile_id}")
            cols = list(body["columns"])
            at = cols.index(link["column"])
            per_at = cols.index(link["per"]) if link["per"] else None
            period = links.period_key(link)
            got: dict[str, Decimal] = {}
            for r in body["rows"]:
                if r[at] is not None:
                    key = str(r[per_at]) if per_at is not None else ""
                    got[key] = got.get(key, Decimal(0)) + _dec(r[at])
            held = stored(ctx, link["id"], ms.version(m), {period})
            count = str(m["value"]).startswith("count")
            kind = "count" if count else "money"
            for per in sorted(set(got) | {c for (p, c) in held if p == period}):
                n, amount = held.get((period, per), (Decimal(0), Decimal(0)))
                wrong += bool(differ(normal(kind, got.get(per, Decimal(0))),
                                     normal(kind, n if count else amount)))
                compared += 1
        except (ApiError, Unreadable, KeyError, TypeError, ValueError, IndexError):
            unread += 1
    yield rule(ctx, "tiles", "builtin_vs_measure",
               "built-in tile totals that differ from the measure they state", wrong, compared)
    yield rule(ctx, "tiles", "builtin_unread", "built-in tiles that could not be read or compared",
               unread, tried)


# ---- 6. record lists ----------------------------------------------------------------------------

def declared_filters() -> list[tuple[str, str, str, str]]:
    """(view, filter column, value, measure) for each filter a list declares as a measured fact
    (``record_lists``: the one place that says which filter IS which measure)."""
    from . import record_lists as rl
    return rl.measured_filters()


def lists(ctx: Ctx):
    """A list's count for a filter that is a measured fact equals that measure's count."""
    from urllib.parse import quote
    pairs = declared_filters()
    apart = total = 0
    for view, column, value, mid in pairs:
        body = ctx.api.get(f"records/list?view={quote(view)}&f={quote(column)}:{quote(value)}"
                           "&limit=1&facets=false")
        shown, held = int(body["total"]), _count_now(ctx, mid)
        apart += abs(shown - held)
        total += held
    yield rule(ctx, "lists", "count_vs_measure",
               "records a list counts differently from its measure", apart, total)


GROUPS: tuple[tuple[str, str, Callable[[Ctx], Iterable[Result]]], ...] = (
    ("invariant.late", "Late purchase orders: every surface and the measure state one count", late),
    ("invariant.po_value", "Purchase order value: unpriced is NULL, the basis says the source",
     po_value),
    ("invariant.po_outstanding", "Purchase order outstanding: the order's figure is its lines' sum",
     po_outstanding),
    ("invariant.owed", "Sales invoices: still owed never above the total, empty only if unknown",
     owed),
    ("invariant.ar_open", "Open receivables: invoices and balances equal Sage's open ledger",
     ar_open),
    ("invariant.currency", "Money measures never add across currencies", currency),
    ("invariant.tiles", "Home and Insights tiles equal the measure's stored values", tiles),
    ("invariant.lists", "A list's measured filter counts what its measure counts", lists),
)
