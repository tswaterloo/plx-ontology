"""Nightly invariants: the figures fixed at the root stay one definition on every surface.

Each rule reads one definition two ways (a view against its own stated rule, or our figure
against the source's own) and counts the rows or figures that break it. A rule is stated as
``count of of`` (``Ctx.disagreements``); ``numbers_check.run`` gives each its change since the
last night's run (``record_quality.track``) and ``ops_alarms_numbers.disagreement_worse``
alarms only a RISING share: a standing disagreement is information, a first run says nothing.
This is the one mechanism of the orders whose header and lines disagree, not a second one.

Generic over the registry and the views: no record, supplier or panel is named, every message
holds counts only, and every read is a bounded read-only statement on the standby (never the
``records`` table). A surface that cannot be read raises ``Unreadable`` (a number that could not
be checked, never a pass).

Groups (ids ``invariant.<group>``; each rule in plain words in ``docs/ops-alarms.md``):
po_value, po_outstanding (an order's outstanding figure against its lines', the source's own two
statements), owed, ar_open (our open receivables against Sage's own, per customer and currency)
and currency. Retired 12-09: late (the late purchase orders are the model's pinned answer, no
measure; ``numbers_checks.late_pos`` holds Home, the sidebar and the list to its one count) and
lists (a list shows the stored columns as the view holds them; no filter is a measure). The
tiles group (measure and built-in tiles against ``biz.measure_values``) is retired with those
tiles (12-09): Home's tiles are the model's own answers, checked against raw SQL truth, not a
catalogue.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping

from .numbers_check import ApiError, Ctx, MATCH, Result, Unreadable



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


# ---- 2. purchase order value --------------------------------------------------------------------

def _po_stated() -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    """``purchase_orders``' per-system money columns as (system, column) and its money
    figures (``PO_STATED``)."""
    from .pg import business_views  # noqa: F401 - its submodules import in this order
    from .pg.business_views_supply import PO_STATED
    money = [spec for spec in PO_STATED if spec.kind == "money"]
    return (tuple((s, f"{s}_{spec.column}") for spec in money for s in spec.props),
            tuple(spec.column for spec in money))


def po_value(ctx: Ctx):
    """An order's money as each system states it (``purchase_orders.<system>_<figure>``): a
    migrated_unverified line keeps the source's figure with its basis beside it (never
    dropped), no system's figure is filled on an order that system holds no copy of (never
    another system's value), and no stated amount is without its currency."""
    cols, figures = _po_stated()
    line = ctx.db.q(
        "/* numbers_check:po_value_lines */ SELECT count(*) FILTER (WHERE amount_basis = "
        "'migrated_unverified'), count(*) FILTER (WHERE amount_basis = 'migrated_unverified' "
        "AND line_total IS NULL AND unit_price IS NULL) FROM biz.purchase_order_lines")[0]
    # strpos, not LIKE '%,x,%': the statement goes through psycopg with parameters, where a
    # literal % is a placeholder (12-14 the whole invariant read "unreadable": got '%,')
    foreign = " OR ".join(f"({c} IS NOT NULL AND strpos(',' || coalesce(source_systems, '') "
                          f"|| ',', ',{s},') = 0)" for s, c in cols)
    loose = " OR ".join(f"({c} IS NOT NULL AND {c}_currency IS NULL)"
                        for c in (*(c for _s, c in cols), *figures))
    po = ctx.db.q(
        f"/* numbers_check:po_value */ SELECT count(*), count(*) FILTER (WHERE {foreign}), "
        f"count(*) FILTER (WHERE {loose}) FROM biz.purchase_orders")[0]
    orders, crossed, uncurrenced = po
    yield rule(ctx, "po_value", "unverified_line_unstated",
               "migrated_unverified lines whose stated unit price and line total were both dropped", line[1], line[0])
    yield rule(ctx, "po_value", "system_value_without_copy",
               "orders showing a system's figure though that system holds no copy of them",
               crossed, orders)
    yield rule(ctx, "po_value", "amount_without_currency",
               "orders with a stated amount whose currency is empty", uncurrenced, orders)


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


GROUPS: tuple[tuple[str, str, Callable[[Ctx], Iterable[Result]]], ...] = (
    ("invariant.po_value", "Purchase order value: each system's own figure, with its currency",
     po_value),
    ("invariant.po_outstanding", "Purchase order outstanding: the order's figure is its lines' sum",
     po_outstanding),
    ("invariant.owed", "Sales invoices: still owed never above the total, empty only if unknown",
     owed),
    ("invariant.ar_open", "Open receivables: invoices and balances equal Sage's open ledger",
     ar_open),
    ("invariant.currency", "Money measures never add across currencies", currency),
)
