"""The fixed, reviewed list of number checks (``operating.numbers_check`` runs them; each in
plain words in ``docs/ops-alarms.md``).

Every check reads a number the way the app serves it (``ctx.api``, the owner reader's API) and
asks the database the same question in its own SQL over ``biz.*`` (``ctx.db``). The SQL is
written here from the figure's definition in words and imports nothing of the app's code path,
the measure catalogue included, but two definitions the app states once: which records are left
out (a test record, ``measures.test_record_sql``; pilot records are read) and which exchange rate is
applied (``fx_rate.applied_sql``). Those are read from the one place, so a check never judges a
figure by a second definition of them.

Subjects (suppliers, customers, people, invoices) are chosen from the database by activity,
never named. A subject the page leaves out is a mismatch (the page is wrong to hide it), not a
skip.

The supplier and customer panels show what the page's account summary serves (``supplier``:
POs counted over the account and its newest message; ``customer``: its orders), as the browser
reads it in ``app/src/lib/record.ts``; the readers here (``panel_*``) repeat that reading from
the same API fields. If the browser's reading changes, change those readers with it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import re
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import numbers_invariants
from . import purchasing_events as _pe
from .fx_rate import applied_sql as _rate_applied
from .measures import test_record_sql as _test_record
from .numbers_check import MATCH, RETIRED, Api, ApiError, Ctx, Result, Unreadable, excerpt

ET = "America/New_York"
SUBJECTS = 5            # suppliers, customers, invoices per run
PEOPLE = 3
PERSON_REL = 0.05       # the one declared tolerance: see ``people_mail``
OWNER_PAGE_SECONDS = 240

# the app's own definitions of a record left out (pilot or test) and of an applied rate, the
# only two this file reads from it: a check that wrote them apart drifted from the figure it checks
OUT_INVOICES = "NOT " + _test_record("sales_invoices")
OUT_LINES = "NOT " + _test_record("sales_invoice_lines")
PILOT_I = _test_record("i")
PILOT_L = _test_record("l")
APPLIED_RATE = _rate_applied()   # i.exchange_rate usable and its source stated (alias i: invoice, l: line)

REGISTRY: list[tuple[str, Callable[[Ctx], Iterable[Result]]]] = []
LABELS: dict[str, str] = {}


def check(base_id: str, label: str):
    def wrap(fn):
        REGISTRY.append((base_id, fn))
        LABELS[base_id] = label
        return fn
    return wrap


# ---- small readers -------------------------------------------------------------------------

def po_key(text: Any) -> str:
    """A purchase order number as one comparable key: "PO 106001", "PO106001" and "106001"."""
    return re.sub(r"\s+", "", re.sub(r"^\s*PO\s*", "", str(text or ""), flags=re.I)).upper()


def served_tile_ids(ctx: Ctx) -> frozenset[str]:
    """The tiles the app serves right now: the ids its own Insights list names (``items``, and
    the ``hidden`` ones a person took off their dashboard but may still be shown). A tile the
    app no longer serves is not in it and is not checked; a list that cannot be read is
    unreadable (said), never an empty answer that would quietly check nothing."""
    body = ctx.api.get("insights")
    if not isinstance(body, Mapping) or not isinstance(body.get("items"), list):
        raise Unreadable("the Insights list has no items")
    problem = body.get("layout_problem") or body.get("problem")
    if problem:
        raise Unreadable(f"the Insights list says it could not be read: {excerpt(problem, 120)}")
    held = body.get("hidden")
    listed = list(body["items"]) + (list(held) if isinstance(held, list) else [])
    return frozenset(str(i["id"]) for i in listed if isinstance(i, Mapping) and i.get("id"))


def tile(ctx: Ctx, tile_id: str) -> Mapping[str, Any]:
    body = ctx.api.get(f"insights/{quote(tile_id, safe='')}")
    if not isinstance(body, Mapping) or "rows" not in body or "columns" not in body:
        raise Unreadable(f"the tile {tile_id} has no rows")
    if body.get("not_measurable"):
        raise Unreadable(f"the tile {tile_id} says it is not measurable: "
                         f"{excerpt(body['not_measurable'], 120)}")
    return body


def tile_points(body: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """The tile's value per ``keys`` columns joined by "|" (a month, a currency)."""
    cols = list(body["columns"])
    if "value" not in cols or any(k not in cols for k in keys):
        raise Unreadable(f"the tile's columns are {cols}, expected {list(keys)} and value")
    out: dict[str, Any] = {}
    for row in body["rows"]:
        r = dict(zip(cols, row))
        key = "|".join(
            str(r[k])[:10] if k == "month" else str(r[k])  # guard-ok: the date part of an ISO day
            for k in keys) or "all"
        if r["value"] is None:
            # a group with no amount at all (purchase orders with no total and so no
            # currency): the tile shows it as a row of its own, with the unread cells said;
            # it holds no figure to compare, so it is left out of both sides
            continue
        out[key] = r["value"]
    return out


def months_of(points: Mapping[str, Any]) -> list[date]:
    return sorted({date.fromisoformat(k.split("|")[0]) for k in points})


def next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def today_et(ctx: Ctx) -> date:
    return ctx.now.astimezone(ZoneInfo(ET)).date()


def keyed(rows: Iterable[tuple], n: int) -> dict[str, Any]:
    """SQL rows (key columns..., value) as {"k1|k2": value}; dates as YYYY-MM-DD."""
    return {"|".join(
        str(c)[:10] if isinstance(c, (date, datetime)) else str(c)  # guard-ok: the date part of a day
        for c in r[:n]) or "all": r[n] for r in rows}


# ---- late purchase orders --------------------------------------------------------------------

def po_test_sql(ctx: Ctx) -> str:
    """The SQL condition "this purchase order is flagged as a test", from the data's own
    flags: an ``is_test``/``test`` column of the order itself when its view has one; false when
    it has none. A Business Central pilot order (``pilot``) is no test: since 12-04 it is a
    real order, counted open and late and flagged as pilot, as the measures count it."""
    cols = {r[0] for r in ctx.db.q(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'biz' "
        "AND table_name = 'purchase_orders' AND column_name IN ('is_test', 'test')")}
    parts = [f"coalesce(po.{c}, false)" for c in sorted(cols)]
    return "(" + (" OR ".join(parts) or "false") + ")"


# A supplier's mail saying the goods arrived (``assist.po_events``, the model's reading of each
# message, kept only with the exact words): the order is not late, its receipt is not posted.
# The message names the order by the handle it was read against: matched by record, whatever
# version the order's handle is now (``purchasing_events.record_key_sql``).
MAIL_DELIVERED = ("EXISTS (SELECT 1 FROM assist.po_events ev, jsonb_array_elements(ev.events) e "
                  "WHERE ev.status = 'ok' AND e->>'kind' = 'delivered' AND "
                  + _pe.record_key_sql("e->>'po'") + " = " + _pe.record_key_sql("po.handle")
                  + ")")


def late_pos_truth(ctx: Ctx) -> dict[str, str]:
    """{PO key: supplier} for every open purchase order past its expected date today: the
    requested-by date, else the supplier's latest stated date (a confirmation or its mail);
    not one its mail says was delivered, not flagged as a test. Keyed by the number staff and
    the supplier use (``supplier_po_number``, else ``po_number``)."""
    rows = ctx.db.q(
        "/* numbers_check:late_pos */ SELECT coalesce(po.supplier_po_number, po.po_number), "
        "po.supplier FROM biz.purchase_orders po "
        "WHERE po.status = 'open' AND coalesce(po.requested_date, po.promised_date) < "
        f"(now() AT TIME ZONE '{ET}')::date AND NOT {MAIL_DELIVERED} AND NOT {po_test_sql(ctx)}")
    return {po_key(r[0]): str(r[1]) for r in rows}


class OwnerLate:
    """The owner's pinned late-PO answer as the store holds it: its face, the one reading of
    it Home's card and the sidebar state (``panel_answers.late_count_of``) and its rows."""

    def __init__(self, got: Mapping[str, Any], count: Any, rows: list[list[Any]]) -> None:
        self.got, self.count, self.rows = got, count, rows

    def shown(self) -> Any:
        """What Home's card and the sidebar state: the count, or that there is none and why
        (a page with no answer shows no number: compared as said, never a 0)."""
        c = self.count
        if c.status == "read":
            return c.total
        return "Not asked" if c.status == "not_asked" else "No count (the answer cannot be listed)"

    def held(self) -> Any:
        """The answer the store holds, read apart: its rows, or that there is none."""
        from operating import panel_store as pa
        if self.got.get("text") is None or pa.rows_of(self.got) is None:
            status, _note = pa.status_of(self.got)
            return "Not asked" if status == "not_asked" else \
                "No count (the answer cannot be listed)"
        return len(self.rows)


def owner_late(ctx: Ctx) -> OwnerLate:
    """The owner's late-PO panel read from the tile store, backend-side: the measure session
    is a service session, shown no per-reader answer (``tiles._not_own``; 12-15 Home and the
    sidebar answered null, the list "not shown while viewing as someone else"). Whose answer:
    the owner reader the session holds the claims of (``GET /api/me``: ``owner``,
    ``principal``). Read once a run."""
    kept = getattr(ctx, "_owner_late", None)
    if kept is not None:
        return kept
    if ctx.app_data is None:
        raise Unreadable("no app data folder to read the owner's pinned answer from")
    me = ctx.api.get("me")
    if not me.get("owner") or not me.get("principal"):
        raise Unreadable("the measure session is not the owner reader: whose answer to read "
                         "is not known")
    if ctx.face_reader is None:
        raise Unreadable("no reader of the stored panel answer was given to this run (the "
                         "nightly entry point, tools/numbers_check_run.py, gives it): the "
                         "owner's late-PO answer is not read")
    from operating import panel_store as pa
    from operating.saved_tiles import TileStore
    (panel,) = pa.serving("home.late")
    got = ctx.face_reader(TileStore(ctx.app_data), str(me["principal"]), panel["id"])
    rows = (pa.rows_of(got) or ([], []))[1] if got.get("text") is not None else []
    kept = OwnerLate(got, pa.late_count_of(got), rows)
    ctx._owner_late = kept
    return kept


@check("late_pos", "Late purchase orders: Home, the sidebar and the late list state the model's "
                   "one answer, and every order it lists is a real purchase order")
def late_pos(ctx: Ctx):
    """Which orders are really late is the model's judgement (its pinned late-PO answer,
    ``operator_api.panel_answers``), never a date rule here: Home's count and the sidebar's
    (``late_count_of``) and the list's rows are the owner's pinned answer read from the store
    (``owner_late``) and must state one number, and each order it lists must be a purchase
    order the database holds (by the number staff and the supplier use), not flagged as a
    test, and not a number another order also carries."""
    yield ctx.compare("late_pos.home_total", "Home: late purchase orders (the model's rows)",
                      "home", "text", lambda: str(owner_late(ctx).shown()),
                      lambda: str(owner_late(ctx).held()))
    yield ctx.compare("late_pos.sidebar_total", "Sidebar: late purchase orders (the model's rows)",
                      "sidebar", "text", lambda: str(owner_late(ctx).shown()),
                      lambda: str(owner_late(ctx).held()))

    def listed_total() -> Any:
        from operating import panel_store as pa
        late = owner_late(ctx)
        status, note = pa.status_of(late.got)
        if status == "failed":
            # a list with no answer to list states no total (12-15: 0 = 0 rows read a match)
            raise Unreadable(f"the late list states no answer (failed): {note or 'no note'}")
        return str(late.shown())
    # a count or what the page says in its place ("Not asked"): compared as said
    yield ctx.compare("late_pos.list_total", "Late list: total against its rows", "late",
                      "text", listed_total, lambda: str(owner_late(ctx).held()))

    def listed_numbers() -> set[str]:
        # each row's order is its first cell, as the list shows it (``late_list``)
        return {po_key(r[0]) for r in owner_late(ctx).rows if r and r[0]}

    key = ("upper(regexp_replace(regexp_replace(coalesce(po.supplier_po_number, "
           "po.po_number), '^\\s*PO\\s*', '', 'i'), '\\s+', '', 'g'))")

    def not_on_record() -> int:
        numbers = listed_numbers()
        if not numbers:
            return 0
        held = {str(r[0]) for r in ctx.db.q(
            f"/* numbers_check:late_listed_held */ SELECT DISTINCT {key} FROM "
            f"biz.purchase_orders po WHERE {key} = ANY(%s)", (sorted(numbers),))}
        return len(numbers - held)
    yield ctx.compare("late_pos.listed_on_record",
                      "Late list: orders listed that no purchase order record carries",
                      "late", "count", not_on_record, lambda: 0)

    def flagged() -> int:
        tests = {po_key(r[0]) for r in ctx.db.q(
            "/* numbers_check:test_pos */ SELECT po.po_number FROM biz.purchase_orders po "
            f"WHERE {po_test_sql(ctx)}")}
        return len(listed_numbers() & tests)
    yield ctx.compare("late_pos.no_test_po", "Late list: purchase orders flagged as test",
                      "late", "count", flagged, lambda: 0)

    # identity: an order is listed under the number staff and its supplier use, never under
    # another system's copy's number another order also carries (BC PO100439 is the Portal's
    # PO100553; the Portal's PO100439 is another supplier's order)
    def shared() -> int:
        numbers = listed_numbers()
        if not numbers:
            return 0
        return len(ctx.db.q(
            f"/* numbers_check:po_number_shared */ SELECT {key} FROM biz.purchase_orders po "
            f"WHERE NOT {po_test_sql(ctx)} AND {key} = ANY(%s) GROUP BY 1 HAVING count(*) > 1",
            (sorted(numbers),)))
    yield ctx.compare("late_pos.number_one_order",
                      "Late list: numbers listed that another order (not a test) also carries",
                      "late", "count", shared, lambda: 0)


# ---- what a sales order is (the business definition the truth side counts) -----------------------
#
# A sales order is an order of record in Sage 300, the live ERP (``of_record``), that is not a
# quote: a Sage quote (order type quote) is an offer, never an order booked. A FileMaker
# order-entry form (a row held only in FileMaker) is a customer PO as it was taken in, with no
# order number, order date or value; the order it becomes is its Sage order, so it is no order
# of its own (counted, it is the same order twice or a forecast line). An order held only in the
# Portal or Business Central (the pilot) has no Sage order: it is not booked, but while open it
# is an open order like any other (a copy of an order of record excepted, ``open_state``).
# docs/ops-alarms.md "What the numbers check counts" says the same in words.
def order_booked(t: str = "") -> str:
    """The SQL condition "this row is a sales order" over ``biz.sales_orders`` (alias ``t``)."""
    p = f"{t}." if t else ""
    return (f"{p}of_record IS TRUE AND {p}order_type IS DISTINCT FROM 'quote' "
            f"AND NOT coalesce({p}is_test, false)")


def order_open(t: str = "") -> str:
    """The SQL condition "this row is an open sales order" over ``biz.sales_orders``."""
    p = f"{t}." if t else ""
    return (f"{p}status = 'open' AND {p}order_type IS DISTINCT FROM 'quote' AND {p}of_record "
            f"IS NOT NULL AND coalesce({p}source_systems, '') <> 'filemaker' "
            f"AND NOT coalesce({p}is_test, false)")


ORDER_BOOKED, ORDER_OPEN = order_booked(), order_open()
# An open order is owed unless a stated fact says otherwise: every line states nothing left to
# ship, or it is another system's copy of an order of record (12-08: no "stale" judgment; a quiet
# order is still owed). Said beside the count, never in it.
ORDER_LIVE = "coalesce(open_state, '') NOT IN ('nothing_outstanding', 'copy_of_record')"


# ---- the Home cards and the Insights canvas tiles -----------------------------------------------

# Each tile: (tile id, key columns of its rows, the database's value per those keys; months of
# the tile are passed as %(months)s for a dated tile). Written from the figure's words.
def _by_month(ctx: Ctx, sql: str, months: list[date], keys: int) -> dict[str, Any]:
    """The database's figure per month (and currency); a group whose sum is NULL (nothing
    amounted) holds no figure, as on the tile side (``tile_points``)."""
    return keyed([r for r in ctx.db.q(sql, {"months": months}) if r[keys] is not None], keys)


def sql_revenue(ctx, months):
    return _by_month(ctx, "/* numbers_check:revenue */ SELECT date_trunc('month', invoice_date)::date, "
                     "revenue_currency, sum(revenue) FROM biz.sales_invoice_lines WHERE " + OUT_LINES + " "
                     "AND date_trunc('month', invoice_date)::date = ANY(%(months)s) GROUP BY 1, 2",
                     months, 2)


def sql_gross_margin(ctx, months):
    return _by_month(ctx, "/* numbers_check:gross_margin */ SELECT date_trunc('month', invoice_date)::date, "
                     "margin_currency, sum(margin) FROM biz.sales_invoice_lines WHERE " + OUT_LINES + " "
                     "AND margin_basis IS DISTINCT FROM 'cost_unknown' "
                     "AND NOT (revenue > 0 AND margin < -4 * revenue) "
                     "AND date_trunc('month', invoice_date)::date = ANY(%(months)s) GROUP BY 1, 2",
                     months, 2)


def sql_orders_booked(ctx, months):
    return _by_month(ctx, "/* numbers_check:orders_booked */ SELECT date_trunc('month', order_date)::date, "
                     f"count(DISTINCT handle) FROM biz.sales_orders WHERE {ORDER_BOOKED} "
                     "AND date_trunc('month', order_date)::date = ANY(%(months)s) GROUP BY 1",
                     months, 1)


def sql_invoices_issued(ctx, months):
    return _by_month(ctx, "/* numbers_check:invoices_issued */ SELECT date_trunc('month', invoice_date)::date, "
                     "count(DISTINCT handle) FROM biz.sales_invoices WHERE " + OUT_INVOICES + " AND document_kind = 'invoice' "
                     "AND date_trunc('month', invoice_date)::date = ANY(%(months)s) GROUP BY 1",
                     months, 1)


def sql_customers_invoiced(ctx, months):
    return _by_month(ctx, "/* numbers_check:customers_invoiced */ SELECT date_trunc('month', invoice_date)::date, "
                     "count(DISTINCT customer_handle) FROM biz.sales_invoices WHERE " + OUT_INVOICES + " AND document_kind = 'invoice' "
                     "AND date_trunc('month', invoice_date)::date = ANY(%(months)s) GROUP BY 1",
                     months, 1)


def sql_late_orders(ctx, _m):
    return {"all": ctx.db.q(
        "/* numbers_check:late_orders */ SELECT count(DISTINCT handle) FROM biz.sales_orders "
        f"WHERE {ORDER_OPEN} AND days_late > 0 AND {ORDER_LIVE}")[0][0]}


def sql_open_orders(ctx, _m):
    return {"all": ctx.db.q(
        "/* numbers_check:open_orders */ SELECT count(DISTINCT handle) FROM biz.sales_orders "
        f"WHERE {ORDER_OPEN} AND {ORDER_LIVE}")[0][0]}


def sql_late_purchase_orders(ctx, _m):
    return {"all": len(late_pos_truth(ctx))}


def sql_overdue_receivables(ctx, _m):
    return keyed(ctx.db.q(
        "/* numbers_check:overdue_receivables */ SELECT amount_due_currency, sum(amount_due) "
        "FROM biz.customer_balances WHERE days_overdue > 0 AND document_type = 'invoice' "
        "GROUP BY 1"), 1)


def sql_batches_on_hold(ctx, _m):
    return {"all": ctx.db.q(
        "/* numbers_check:batches_on_hold */ SELECT count(DISTINCT handle) FROM biz.batches "
        "WHERE status = 'Realized' AND quality_status = 'On-Hold' AND realized_date >= "
        f"(now() AT TIME ZONE '{ET}')::date - 365")[0][0]}


def sql_batches_produced(ctx, months):
    return _by_month(ctx, "/* numbers_check:batches_produced */ SELECT date_trunc('month', realized_date)::date, "
                     "count(DISTINCT handle) FROM biz.batches WHERE status = 'Realized' "
                     "AND date_trunc('month', realized_date)::date = ANY(%(months)s) GROUP BY 1",
                     months, 1)


def sql_batches_rejected(ctx, months):
    return _by_month(ctx, "/* numbers_check:batches_rejected */ SELECT date_trunc('month', realized_date)::date, "
                     "count(DISTINCT handle) FROM biz.batches WHERE status = 'Realized' "
                     "AND quality_status = 'Rejected' "
                     "AND date_trunc('month', realized_date)::date = ANY(%(months)s) GROUP BY 1",
                     months, 1)


def sql_purchase_orders_placed(ctx, months):
    return _by_month(ctx, "/* numbers_check:purchase_orders_placed */ SELECT date_trunc('month', order_date)::date, "
                     "count(DISTINCT handle) FROM biz.purchase_orders "
                     "WHERE status IS DISTINCT FROM 'draft' "
                     "AND date_trunc('month', order_date)::date = ANY(%(months)s) GROUP BY 1",
                     months, 1)


def sql_purchases_ordered(ctx, months):
    from operating.measures import where_sql
    return _by_month(ctx, "/* numbers_check:purchases_ordered */ SELECT date_trunc('month', order_date)::date, "
                     "lines_total_currency, sum(lines_total) FROM biz.purchase_orders "
                     "WHERE " + where_sql("purchases_ordered", "purchase_orders") + " "
                     "AND date_trunc('month', order_date)::date = ANY(%(months)s) GROUP BY 1, 2",
                     months, 2)


def sql_payables_open(ctx, _m):
    return keyed(ctx.db.q(
        "/* numbers_check:payables_open */ SELECT amount_due_currency, sum(amount_due) "
        "FROM biz.supplier_balances GROUP BY 1"), 1)


def sql_payables_overdue(ctx, _m):
    return keyed(ctx.db.q(
        "/* numbers_check:payables_overdue */ SELECT amount_due_currency, sum(amount_due) "
        "FROM biz.supplier_balances WHERE days_overdue > 0 AND document_type = 'invoice' "
        "GROUP BY 1"), 1)


# (check id, tile id, row key columns, kind, database reader, dated)
TILES = (
    ("revenue", "measure_revenue", ("month", "revenue_currency"), "money", sql_revenue, True),
    ("gross_margin", "measure_gross_margin", ("month", "margin_currency"), "money",
     sql_gross_margin, True),
    ("orders_booked", "measure_orders_booked", ("month",), "count", sql_orders_booked, True),
    ("invoices_issued", "measure_invoices_issued", ("month",), "count", sql_invoices_issued, True),
    ("customers_invoiced", "measure_customers_invoiced", ("month",), "count",
     sql_customers_invoiced, True),
    ("late_orders", "measure_late_orders", (), "count", sql_late_orders, False),
    ("open_orders", "measure_open_orders", (), "count", sql_open_orders, False),
    ("late_purchase_orders", "measure_late_purchase_orders", (), "count",
     sql_late_purchase_orders, False),
    ("receivables_overdue", "measure_receivables_overdue_net", ("amount_due_currency",), "money",
     sql_overdue_receivables, False),
    ("batches_on_hold", "measure_batches_on_hold", (), "count", sql_batches_on_hold, False),
    ("batches_produced", "measure_batches_produced", ("month",), "count", sql_batches_produced,
     True),
    ("batches_rejected", "measure_batches_rejected", ("month",), "count", sql_batches_rejected,
     True),
    ("purchase_orders_placed", "measure_purchase_orders_placed", ("month",), "count",
     sql_purchase_orders_placed, True),
    ("purchases_ordered", "measure_purchases_ordered", ("month", "lines_total_currency"), "money",
     sql_purchases_ordered, True),
    ("payables_open", "measure_payables_open", ("amount_due_currency",), "money",
     sql_payables_open, False),
    ("payables_overdue", "measure_payables_overdue", ("amount_due_currency",), "money",
     sql_payables_overdue, False),
)
TILE_LABEL = {
    "revenue": "Revenue invoiced, per month and currency",
    "gross_margin": "Gross margin, per month and currency",
    "orders_booked": "Sales orders booked, per month",
    "invoices_issued": "Sales invoices issued, per month",
    "customers_invoiced": "Customers invoiced, per month",
    "late_orders": "Late sales orders now", "open_orders": "Open sales orders now",
    "late_purchase_orders": "Late purchase orders now",
    "receivables_overdue": "Overdue receivables per currency",
    "batches_on_hold": "Batches on QC hold now",
    "batches_produced": "Batches produced, per month",
    "batches_rejected": "Batches rejected by QC, per month",
    "purchase_orders_placed": "Purchase orders placed, per month",
    "purchases_ordered": "Purchase order value before tax, per month and currency",
    "payables_open": "Payables open per currency",
    "payables_overdue": "Payables overdue (invoices) per currency",
}


def _tile_check(name, tile_id, keys, kind, reader, dated):
    def run(ctx: Ctx):
        if tile_id not in served_tile_ids(ctx):
            return    # the app no longer serves this tile: nothing is shown, nothing to check

        def page():
            return tile_points(tile(ctx, tile_id), keys)

        def truth():
            months = months_of(page()) if dated else []
            return reader(ctx, months)
        yield ctx.compare(f"tile.{name}", f"Insights tile: {TILE_LABEL[name]}",
                          f"insights/{tile_id}", kind, page, truth)
    return run


for _spec in TILES:
    check(f"tile.{_spec[0]}", f"Insights tile: {TILE_LABEL[_spec[0]]}")(_tile_check(*_spec))


# The Schedule's late orders headline: the same figure as the late_orders tile and Home card
# (one definition), checked against this file's own words for it (``sql_late_orders``).
@check("schedule.late_orders", "Schedule: late sales orders now")
def schedule_late_orders(ctx: Ctx):
    def page():
        backlog = ctx.api.get("schedule/overview?limit=1&offset=0").get("open_backlog") or {}
        if backlog.get("late_active_count") is None:
            raise Unreadable("the schedule says its late orders were not counted")
        return {"all": backlog["late_active_count"]}
    yield ctx.compare("schedule.late_orders", "Schedule: late sales orders now",
                      "schedule/overview", "count", page, lambda: sql_late_orders(ctx, []))


# Home's "Overdue receivables by customer" (the receivables_to_chase tile): what each customer
# owes past due in each currency and how much of it is over 60 days: its overdue open invoices,
# gross, the one definition Pulse and the Ask use (a customer's unapplied cash is its own line,
# never taken off: a receipt left unapplied for 989 days made PHILLIP ADAM's overdue read
# -CA$157, 12-02 audit; 12-05 Pulse netted one customer's cash against another's debt).
@check("tile.receivables_to_chase", "Home and Insights: overdue receivables by customer")
def receivables_to_chase(ctx: Ctx):
    if "receivables_to_chase" not in served_tile_ids(ctx):
        return    # the app no longer serves this tile: nothing is shown, nothing to check

    def rows() -> list[dict[str, Any]]:
        body = ctx.api.get("insights/receivables_to_chase")
        if not isinstance(body, Mapping) or "rows" not in body:
            raise Unreadable("the receivables tile has no rows")
        return [dict(zip(body["columns"], r)) for r in body["rows"]]

    def page(col: str) -> dict[str, Any]:
        return {f"{r['customer']}|{r['currency']}": r[col] or 0 for r in rows()}

    def truth(col: str) -> dict[str, Any]:
        got = ctx.db.q(
            "/* numbers_check:receivables_by_customer */ SELECT customer, amount_due_currency, "
            "sum(amount_due) FILTER (WHERE days_overdue > 0 AND document_type = 'invoice'), "
            "coalesce(sum(amount_due) FILTER (WHERE days_overdue > 60 AND "
            "document_type = 'invoice'), 0) "
            "FROM biz.customer_balances WHERE amount_due IS NOT NULL GROUP BY 1, 2 "
            "HAVING sum(amount_due) FILTER (WHERE days_overdue > 0 AND "
            "document_type = 'invoice') > 0")
        i = 2 if col == "overdue" else 3
        return {f"{r[0]}|{r[1]}": r[i] for r in got}
    for col, label in (("overdue", "overdue invoices"), ("overdue_over_60", "over 60 days")):
        yield ctx.compare(f"tile.receivables_to_chase.{col}", f"Overdue receivables by customer: {label}",
                          "insights/receivables_to_chase", "money",
                          lambda col=col: page(col), lambda col=col: truth(col))


# The Home cards of the owner's starting Home (app/src/app/(w)/home-modules.ts, preset "exec"):
# three KPI cards and the pulse list, each the latest point of its tile.
HOME_CARDS = ("revenue", "gross_margin", "orders_booked", "receivables_overdue")


def _home_card(name):
    spec = next(s for s in TILES if s[0] == name)
    _n, tile_id, keys, kind, reader, dated = spec

    def run(ctx: Ctx):
        if tile_id not in served_tile_ids(ctx):
            return    # not served now: no card to check

        def latest(points: Mapping[str, Any]) -> dict[str, Any]:
            if not dated:
                return dict(points)
            top = sorted({k.split("|")[0] for k in points})[-2:]   # the value and the one it is set against
            return {k: v for k, v in points.items() if k.split("|")[0] in top}

        def truth():
            points = latest(tile_points(tile(ctx, tile_id), keys))
            months = months_of(points) if dated else []
            return {k: v for k, v in reader(ctx, months).items() if k in points}
        yield ctx.compare(f"home_card.{name}", f"Home card: {TILE_LABEL[name]} (latest)",
                          f"home, insights/{tile_id}", kind,
                          lambda: latest(tile_points(tile(ctx, tile_id), keys)), truth)
    return run


for _name in HOME_CARDS:
    check(f"home_card.{_name}", f"Home card: {TILE_LABEL[_name]} (latest)")(_home_card(_name))


# The Home and Insights revenue and gross margin cards state ONE total in CAD (each USD amount at
# the exchange rate its own Sage invoice states) beside the two currencies. The page side is
# the audit the cards read (``finance/currency-audit``, as the Home and Insights cards ask it:
# a year back to the open month); the database side is this file's own words: each non-pilot
# line's amount times the rate of its own invoice (CAD at 1; USD with no stated rate is in
# neither side; another currency is not converted).
def _audit_months(ctx: Ctx) -> list[Mapping[str, Any]]:
    today = today_et(ctx)
    since = (today.replace(day=1) - timedelta(days=400)).replace(day=1)
    body = ctx.api.get(f"finance/currency-audit?since={since.isoformat()}"
                       f"&until={next_month(today).isoformat()}")
    months = body.get("months") if isinstance(body, Mapping) else None
    if not isinstance(months, list) or not months:
        raise Unreadable("the currency audit has no months")
    return sorted(months, key=lambda b: str(b.get("period")))[-2:]   # the value and the one it is set against


def _combined_card(name: str, label: str, fields: tuple[str, str, str], sql_for):
    cad_f, usd_f, total_f = fields

    def run(ctx: Ctx):
        def page():
            out: dict[str, Any] = {}
            for b in _audit_months(ctx):
                month = str(b["period"])[:7]
                out[f"{month}|CAD"], out[f"{month}|USD"] = b[cad_f], b[usd_f]
                out[f"{month}|total in CAD"] = b[total_f]
            return out

        def truth():
            months = [date.fromisoformat(str(b["period"])[:7] + "-01") for b in _audit_months(ctx)]
            out: dict[str, Any] = {}
            for m, cur, amount, converted in ctx.db.q(sql_for, {"months": months}):
                key = str(m)[:7]  # guard-ok: the year-month of a date
                out[f"{key}|{cur}"] = amount
                out[f"{key}|total in CAD"] = out.get(f"{key}|total in CAD", Decimal(0)) + converted
            for m in months:   # a month with no USD (or CAD) holds 0 of it on the audit
                for part in ("CAD", "USD"):
                    out.setdefault(f"{str(m)[:7]}|{part}", Decimal(0))  # guard-ok: year-month
                out.setdefault(f"{str(m)[:7]}|total in CAD", Decimal(0))  # guard-ok: year-month
            return out
        yield ctx.compare(f"home_card.{name}", label, "home, insights, finance/currency-audit",
                          "money", page, truth)
    return run


_COMBINED_SQL = (
    "SELECT date_trunc('month', l.invoice_date)::date, l.{cur}, sum(l.{amt}), "
    "sum(l.{amt} * CASE WHEN l.{cur} = 'CAD' THEN 1 WHEN {applied} THEN i.exchange_rate "
    "ELSE 0 END) FROM biz.sales_invoice_lines l LEFT JOIN biz.sales_invoices i "
    "ON i.handle = l.invoice_handle AND NOT {pilot_i} WHERE NOT {pilot_l} {extra} "
    "AND l.{cur} IN ('CAD', 'USD') AND date_trunc('month', l.invoice_date)::date = ANY(%(months)s) "
    "GROUP BY 1, 2")

check("home_card.revenue_combined",
      "Home and Insights card: Revenue invoiced, CAD and USD, and the total in CAD at each invoice's rate (latest)")(
    _combined_card(
        "revenue_combined",
        "Home and Insights card: Revenue invoiced, CAD and USD, and the total in CAD at each invoice's rate (latest)",
        ("cad_amount", "usd_amount", "functional_cad"),
        "/* numbers_check:revenue_combined */ " + _COMBINED_SQL.format(cur="revenue_currency", amt="revenue", extra="",
                                                   pilot_i=PILOT_I, pilot_l=PILOT_L, applied=APPLIED_RATE)))

check("home_card.margin_combined",
      "Home and Insights card: Gross margin, CAD and USD, and the total in CAD at each invoice's rate (latest)")(
    _combined_card(
        "margin_combined",
        "Home and Insights card: Gross margin, CAD and USD, and the total in CAD at each invoice's rate (latest)",
        ("margin_cad", "margin_usd", "margin_functional_cad"),
        "/* numbers_check:margin_combined */ " + _COMBINED_SQL.format(
            cur="margin_currency", amt="margin", pilot_i=PILOT_I, pilot_l=PILOT_L, applied=APPLIED_RATE,
            extra="AND l.margin_basis IS DISTINCT FROM 'cost_unknown' "
                  "AND NOT (l.revenue > 0 AND l.margin < -4 * l.revenue)")))


# ---- the Weekly review ----------------------------------------------------------------------

@check("weekly", "Weekly review headline numbers")
def weekly(ctx: Ctx):
    """Retired, said in the output: since 12-09 the weekly review is the model's own free text
    (No templates), so it states no fixed figure to compare; reading numbers out
    of its prose would be guessing."""
    yield Result("weekly", LABELS.get("weekly", "weekly"), "brief/weekly", "text", RETIRED,
                 detail="retired: the weekly review is free text (12-09)")


# ---- supplier and customer panels --------------------------------------------------------------

def object_page(ctx: Ctx, kind: str, handle: str) -> Mapping[str, Any]:
    path = f"object/{kind}/{quote(handle, safe='')}?quick=1"
    return ctx.api.get(path, settled=lambda b: isinstance(b, Mapping) and not b.get("reading"))


NONE_FOUND = "None found"
DATE_KEYS = ("row.received_at", "received_at", "receivedDateTime", "row.receivedDateTime",
             "row.sent_at", "sent_at", "sentDateTime", "row.sentDateTime", "row.date", "date",
             "row.created_at", "created_at", "createdDateTime", "row.modified_at", "modified_at",
             "lastModifiedDateTime", "at", "timestamp")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _linked_day(item: Mapping[str, Any]) -> Optional[str]:
    at = str(item.get("at") or "").strip()
    if at:
        return at
    fields = (item.get("source") or {}).get("fields") or {}
    for key in DATE_KEYS:
        v = fields.get(key)
        if isinstance(v, str) and ISO_DAY.match(v.strip()):
            return v.strip()
    for key, v in fields.items():
        named = re.search(r"(?:date|time|sent|received|created|_at)$", key, re.I)  # guard-ok: the browser's own date-field rule, repeated so the check reads the date the page shows
        if named and isinstance(v, str) and ISO_DAY.match(v.strip()):
            return v.strip()
    return None


NOT_READ = "Not read"
NOT_COUNTED = "Not counted"


def _said(summary: Mapping[str, Any], part: str) -> bool:
    return any(str(n).startswith(part) for n in summary.get("not_established") or ())


def panel_last_message(page: Mapping[str, Any]) -> str:
    """The "Last message" the panel shows (``supplierLastMessage`` in app/src/lib/record.ts):
    the account summary's newest message (``supplier.last_message``), "Not read" when the
    summary says it could not be read; a page without the summary, the newest dated mail or
    Teams item linked to the record, else the newest dated mail in its activity; a day. No
    message at all is what the panel says, "None found": a shown value that is compared, not
    an unreadable one."""
    summary = page.get("supplier")
    if isinstance(summary, Mapping):
        last = summary.get("last_message") or {}
        if last.get("at") and last.get("source"):
            return str(last["at"])[:10]
        return NOT_READ if _said(summary, "Last message") else NONE_FOUND
    days = [d for d in (_linked_day(i) for i in page.get("linked") or ()
                        if i.get("kind") in ("email", "teams")) if d]
    if not days:
        days = [e["at"] for e in page.get("timeline") or ()
                if e.get("system") in ("Email", "Teams") and e.get("at") and e.get("source")]
    return max(days)[:10] if days else NONE_FOUND


def panel_pos_on_record(page: Mapping[str, Any]) -> Any:
    """The panel's "POs on record": the account summary's count (``supplier.orders_total``,
    "Not counted" when it is not served); a page without the summary, the purchase orders it
    lists."""
    summary = page.get("supplier")
    if isinstance(summary, Mapping):
        n = summary.get("orders_total")
        return n if isinstance(n, int) and not isinstance(n, bool) else NOT_COUNTED
    return sum(1 for r in page.get("related") or () if re.match(r"^PurchaseOrder$", r.get("type", "")))


def _last_message_check(ctx: Ctx, id: str, label: str, panel: Callable[[], Mapping[str, Any]],
                        handle: str, column: str, route: str) -> Result:
    shown: dict[str, str] = {}

    def page() -> str:
        shown["day"] = panel_last_message(panel())
        return shown["day"]

    def truth() -> str:
        rows = ctx.db.q(f"/* numbers_check:last_message */ SELECT (max(received_at) AT TIME ZONE 'UTC')::date, "
                        f"(max(received_at) AT TIME ZONE '{ET}')::date FROM biz.emails "
                        f"WHERE {column} @> ARRAY[%s]", (handle,))
        utc_day, local = rows[0]
        if utc_day is None:
            return NONE_FOUND   # no message tagged to it: the panel must say so
        # the panel formats a day in the reader's zone: either calendar day of the same
        # instant is the same message
        return str(local) if shown.get("day") == str(local) else str(utc_day)
    return ctx.compare(id, label, route, "text", page, truth)


# a purchase order placed: not a draft. A Business Central pilot order (``pilot``: issued by no
# other system) is a real order since 12-04, counted and flagged as pilot
PO_PLACED = "po.status IS DISTINCT FROM 'draft'"


def account_page(ctx: Ctx, view: str, kind: str, handle: str) -> Mapping[str, Any]:
    """An account's page opened at its own record: the first record its lineage names (the
    object the row was made from, the id the app links the page by). Any record of a merged
    account serves the account summary. Not by the code the row shows: a merged account's
    code joins its copies' codes ("PETR11 / V04400") and opens no page (12-14 live: 4 of the
    5 busiest suppliers 404), nor through an invoice's customer link (an invoice held only as
    a Sage receivables document has no invoice page: 12-14, a customer 404). A lineage
    naming no record is unreadable, never a 0."""
    ours = [r[0] for r in ctx.db.q(
        f"/* numbers_check:{view}_records */ SELECT o FROM biz.lineage, "
        "unnest(object_ids) WITH ORDINALITY AS r(o, n) WHERE view = %s AND handle = %s "
        "ORDER BY n", (view, handle))]
    if not ours:
        raise Unreadable(f"the {view} row's lineage names no record to open its page by")
    return object_page(ctx, kind, ours[0])


@check("supplier", "Supplier panels: POs on record and last message, the five busiest suppliers")
def suppliers(ctx: Ctx):
    rows = ctx.db.q("/* numbers_check:top_suppliers */ SELECT s.handle, s.name, s.supplier_code, "
                    f"count(DISTINCT po.handle) FILTER (WHERE {PO_PLACED}) n FROM biz.suppliers s "
                    "JOIN biz.purchase_orders po ON po.supplier_handle = s.handle "
                    "GROUP BY s.handle, s.name, s.supplier_code "
                    "ORDER BY n DESC, s.handle LIMIT %s", (SUBJECTS,))
    if not rows:
        raise Unreadable("no supplier with purchase orders in biz.suppliers")
    for i, (handle, name, code, n) in enumerate(rows, 1):
        route = f"object/Supplier ({name})"

        def panel(handle=handle):
            return account_page(ctx, "suppliers", "Supplier", handle)
        yield ctx.compare(f"supplier.{i}.pos", f"Supplier {name}: POs on record", route, "count",
                          lambda panel=panel: panel_pos_on_record(panel()), lambda n=n: n)
        yield _last_message_check(ctx, f"supplier.{i}.last_message",
                                  f"Supplier {name}: last message", panel, handle, "suppliers",
                                  route)


@check("customer", "Customer panels: orders, open orders and sales this year, the five busiest customers")
def customers(ctx: Ctx):
    rows = ctx.db.q(
        "/* numbers_check:top_customers */ SELECT c.handle, c.name, count(DISTINCT o.handle) "
        f"FILTER (WHERE {order_booked('o')}) n "
        "FROM biz.customers c JOIN biz.sales_orders o ON o.customer_handle = c.handle "
        "GROUP BY c.handle, c.name ORDER BY n DESC, c.handle LIMIT %s", (SUBJECTS,))
    if not rows:
        raise Unreadable("no customer with orders in biz.customers")
    for i, (handle, name, n) in enumerate(rows, 1):
        route = f"object/Customer ({name})"

        def summary(handle=handle) -> Mapping[str, Any]:
            page = account_page(ctx, "customers", "Customer", handle)
            if not page.get("customer"):
                raise Unreadable("the page has no customer summary")
            return page["customer"]

        def shown_total(summary=summary):
            c = summary()
            return c["orders_total"] if c.get("orders_total") is not None else c["orders_at_least"]
        yield ctx.compare(f"customer.{i}.orders", f"Customer {name}: orders", route, "count",
                          shown_total, lambda n=n: n)
        yield ctx.compare(
            f"customer.{i}.open_orders", f"Customer {name}: open orders", route, "count",
            lambda summary=summary: summary()["open_orders"],
            lambda h=handle: ctx.db.q(
                "/* numbers_check:open_orders_of */ SELECT count(DISTINCT handle) FROM biz.sales_orders "
                f"WHERE customer_handle = %s AND {ORDER_OPEN} AND {ORDER_LIVE}", (h,))[0][0])
        yield _sales_year_check(ctx, f"customer.{i}.sales_ytd", f"Customer {name}: sales this year",
                                handle)


def _sales_year_check(ctx: Ctx, id: str, label: str, handle: str) -> Result:
    """The account page's "Sales this year" (``/api/biz/page``, the section ``years``): the
    first period's column, named "<year> to <MM-DD>", against the customer's invoices before
    tax in that span, test invoices left out."""
    span: dict[str, date] = {}

    def page() -> dict[str, Any]:
        body = ctx.api.get(f"biz/page?kind=customer&h={quote(handle, safe='')}")
        section = next((s for s in body.get("sections") or () if s.get("key") == "years"), None)
        if section is None:
            raise Unreadable("the account page has no yearly sales section")
        cols = section["columns"]
        hit = next(((j, re.match(r"^(\d{4}) to (\d{2})-(\d{2})$", c)) for j, c in enumerate(cols)
                    if re.match(r"^(\d{4}) to (\d{2})-(\d{2})$", c)), None)
        if hit is None:
            raise Unreadable(f"no 'year to MM-DD' column in {cols}")
        j, m = hit
        span["a"], span["b"] = date(int(m.group(1)), 1, 1), date(int(m.group(1)), int(m.group(2)),
                                                                    int(m.group(3)))
        shown = {str((r[0] or {}).get("text")): ((r[j] or {}).get("money") or {}).get("amount")
                 for r in section["rows"]}
        # a currency whose first-period cell is blank shows nothing: a difference when the
        # database has sales in it, not an unreadable page
        return {c: v for c, v in shown.items() if v is not None}

    def truth() -> dict[str, Any]:
        rows = ctx.db.q("/* numbers_check:sales_ytd */ SELECT subtotal_currency, sum(subtotal) "
                        "FROM biz.sales_invoices WHERE customer_handle = %(h)s AND " + OUT_INVOICES + " "
                        "AND invoice_date BETWEEN %(a)s AND %(b)s GROUP BY 1",
                        {"h": handle, "a": span["a"], "b": span["b"]})
        return {str(c): v for c, v in rows}
    return ctx.compare(id, label, "biz/page customer", "money", page, truth)


# ---- people --------------------------------------------------------------------------------------

@check("people_mail", "Team page: mail received by the three busiest mailboxes in 28 days")
def people_mail(ctx: Ctx):
    """Mail received in the Team page's 28 days (ET days ending at its ``window_to``): the
    distinct messages to or cc the person from anyone else, not from a bulk sender. The page's
    own rule leaves out "automated" senders by a sender-name test the data does not hold, so the
    two can differ by a few percent on a healthy page: this is the one check with a declared
    tolerance (5%), wide enough for that and far inside the failures it exists for (3 against
    1,211)."""
    team = ctx.api.get("team")
    to = date.fromisoformat(str(team["window_to"])[:10])  # guard-ok: the date part of an ISO day
    start = to - timedelta(days=27)
    people = {str(p["name"]).strip().lower(): p for p in team["people"] if not p.get("shared")}
    window = (f"(e.received_at AT TIME ZONE '{ET}')::date BETWEEN %(a)s AND %(b)s")
    # the busiest mailboxes of people with a name of their own (a name two staff rows share
    # cannot be matched to one Team row); a person the Team page does not list at all (a
    # test account) is passed over to the next
    ranked = ctx.db.q(
        "/* numbers_check:top_mailboxes */ SELECT s.name, lower(s.email) FROM biz.staff s JOIN ("
        f"SELECT e.mailbox, count(*) c FROM biz.emails e WHERE {window} "
        "AND NOT coalesce(e.mailbox_shared, false) GROUP BY e.mailbox) m ON m.mailbox = s.person_id "
        "WHERE s.email IS NOT NULL AND (SELECT count(*) FROM biz.staff t WHERE t.name = s.name) = 1 "
        "ORDER BY m.c DESC, s.name LIMIT %(n)s", {"a": start, "b": to, "n": PEOPLE * 3})
    rows = [r for r in ranked if str(r[0]).strip().lower() in people][:PEOPLE]
    if not rows:
        raise Unreadable("no busy mailbox belongs to a person the Team page lists")
    for i, (name, email) in enumerate(rows, 1):
        def page(name=name):
            person = people.get(name.strip().lower())
            if person is None:
                raise Unreadable(f"{name} is not on the Team page")
            return person["d28"]["mail_received"]

        def truth(email=email):
            return ctx.db.q(
                "/* numbers_check:person_mail */ SELECT count(DISTINCT e.message_id) FROM biz.emails e "
                "WHERE (e.to_addresses || e.cc_addresses) @> ARRAY[%(m)s] AND NOT coalesce(e.is_bulk, false) "
                f"AND lower(coalesce(e.sender, '')) <> %(m)s AND {window}",
                {"m": email, "a": start, "b": to})[0][0]
        res = ctx.compare(f"people_mail.{i}", f"Team: {name}, mail received in 28 days", "team",
                          "count", page, truth)
        if res.status == "mismatch" and isinstance(res.page, int) and isinstance(res.truth, int) \
                and res.truth and abs(res.page - res.truth) <= PERSON_REL * res.truth:
            res.status, res.detail = "match", f"within {PERSON_REL:.0%} (page {res.page}, database {res.truth})"
        yield res


# ---- invoices ------------------------------------------------------------------------------------

MONEY_TAIL = re.compile(r"([\d,]+(?:\.\d+)?)\s+([A-Z]{3})\s*$")


def fact_texts(page: Mapping[str, Any]) -> list[str]:
    return [str(f.get("text") or "") for f in page.get("facts") or ()]


def fact_money(page: Mapping[str, Any], label: str) -> tuple[Decimal, str]:
    for text in fact_texts(page):
        if text.startswith(label + ":"):
            hit = MONEY_TAIL.search(text)
            if hit:
                return Decimal(hit.group(1).replace(",", "")), hit.group(2)
    raise Unreadable(f"the invoice page has no {label!r}")


def page_lines(page: Mapping[str, Any]) -> tuple[Decimal, int]:
    amounts = []
    for text in fact_texts(page):
        if re.match(r"^Line \d+:", text):
            hit = MONEY_TAIL.search(text)
            if not hit:
                raise Unreadable(f"a line shows no amount: {excerpt(text, 60)!r}")
            amounts.append(Decimal(hit.group(1).replace(",", "")))
    count = next((int(re.search(r"(\d+)\s*$", t).group(1)) for t in fact_texts(page)
                  if t.startswith("Line count:") and re.search(r"(\d+)\s*$", t)), None)
    if count is not None and count != len(amounts):
        raise Unreadable(f"the page lists {len(amounts)} of its {count} lines")
    return sum(amounts, Decimal(0)), len(amounts)


# a row an invoice record was read into (its lineage names a SalesInvoice object)
_INVOICE_RECORD = "EXISTS (SELECT 1 FROM unnest(l.object_ids) o WHERE starts_with(o, 'SalesInvoice:'))"
_HAS_RECORD = ("EXISTS (SELECT 1 FROM biz.lineage l WHERE l.view = 'sales_invoices' "
               f"AND l.handle = sales_invoices.handle AND {_INVOICE_RECORD})")


@check("invoice", "Invoice pages: total, and lines adding up to the header, five invoices")
def invoices(ctx: Ctx):
    """Five invoices from the database: the three largest of the last 90 days and the two
    newest, none a test invoice, each with an invoice record (a SalesInvoice its lineage
    names): a row held only as a Sage receivables document has no invoice page (records are
    Ask capabilities, owner 12-02), so it is counted in a note, not opened."""
    rows = ctx.db.q(
        "/* numbers_check:invoice_subjects */ (SELECT handle, invoice_number, total, total_currency, subtotal "
        "FROM biz.sales_invoices WHERE " + OUT_INVOICES + f" AND document_kind = 'invoice' AND {_HAS_RECORD} AND invoice_date >= (now() AT TIME ZONE '{ET}')::date - 90 "
        "ORDER BY total DESC NULLS LAST, handle LIMIT 3) UNION (SELECT handle, invoice_number, total, "
        "total_currency, subtotal FROM biz.sales_invoices WHERE " + OUT_INVOICES + f" AND document_kind = 'invoice' AND {_HAS_RECORD} ORDER BY invoice_date DESC, "
        "handle LIMIT 2)")
    if not rows:
        raise Unreadable("no invoice in biz.sales_invoices")
    only_ar, of = ctx.db.q(
        "/* numbers_check:invoice_receivables_only */ SELECT count(*) FILTER (WHERE NOT EXISTS "
        "(SELECT 1 FROM biz.lineage l WHERE l.view = 'sales_invoices' AND l.handle = i.handle "
        f"AND {_INVOICE_RECORD})), count(*) FROM biz.sales_invoices i")[0]
    ctx.notes.append(f"{only_ar} of {of} invoice rows are held only as a Sage receivables "
                     "document (no invoice record or page; Ask reads them)")
    for handle, number, total, currency, subtotal in rows:
        route = f"object/SalesInvoice ({number})"
        yield ctx.compare(
            f"invoice.{number}.total", f"Invoice {number}: total", route, "money",
            lambda n=number: {fact_money(object_page(ctx, "SalesInvoice", n), "Total amount")[1]:
                              fact_money(object_page(ctx, "SalesInvoice", n), "Total amount")[0]},
            lambda: {currency: total})
        yield ctx.compare(
            f"invoice.{number}.lines", f"Invoice {number}: lines add up to the subtotal", route,
            "money", lambda n=number: {"lines": page_lines(object_page(ctx, "SalesInvoice", n))[0]},
            lambda: {"lines": subtotal})


@check("invoice_lines_reconcile", "Every invoice's lines add up to its subtotal (the alarm's own query)")
def invoice_lines_reconcile(ctx: Ctx):
    from . import ops_alarms_invoices as inv
    reader = ctx.invoice_reader or inv.read

    coverage = ""
    named = ""

    def page():
        nonlocal coverage, named
        total, bad = reader(getattr(ctx.db, "dsn", None))
        if not total:
            raise Unreadable("no invoice readable in biz.sales_invoices")
        unknown = sum(r["subtotal"] is None for r in bad)
        if unknown:
            coverage = f"{total - unknown} of {total} invoices evaluated, {unknown} without a subtotal"
            if unknown == total:
                raise Unreadable(coverage)
        differ = [r for r in bad if r["subtotal"] is not None]
        if differ:
            # which invoices and why, so a difference that is gone by morning can still be
            # looked at (12-15: "page 18, database 0" named none)
            named = "first: " + "; ".join(
                f"{r.get('invoice_number') or r.get('handle')} ({inv._why(r)})"
                for r in differ[:inv.NAMED])
        return len(differ)

    result = ctx.compare("invoice_lines_reconcile", "Invoices whose lines do not add up to the subtotal",
                         "database", "count", page, lambda: 0)
    if result.page is not None:
        result.detail = ". ".join(filter(None, (result.detail, coverage, named)))
    yield result


# ---- the invariants (operating/numbers_invariants.py): one definition on every surface --------------
# Their rules are counts judged by a RISING share (``ops_alarms_numbers.disagreement_worse``).
for _id, _label, _fn in numbers_invariants.GROUPS:
    check(_id, _label)(_fn)

# Sage's inventory history, restated in each item's stocking unit, must add up to its on hand
# (``stock_history.on_hand_change_stock_unit`` summed per item against
# ``item_stock_by_location.on_hand`` summed over locations). The SQL reads the views' columns
# only; the unit restating is the view's one definition (``business_views_stock``).
STOCK_RECONCILE_SQL = (
    "/* numbers_check:stock_reconcile */ SELECT cause, count(*) FROM (SELECT CASE "
    "WHEN h.unconverted > 0 THEN 'unit_not_convertible' "
    "WHEN abs(coalesce(h.converted, 0) - coalesce(s.on_hand, 0)) < 0.0005 THEN 'reconciles' "
    "WHEN s.product_handle IS NULL THEN 'no_on_hand_record' "
    "WHEN s.on_hand > coalesce(h.converted, 0) THEN 'opening_balance_before_history' "
    "ELSE 'history_exceeds_on_hand' END AS cause "
    "FROM (SELECT product_handle, sum(on_hand_change_stock_unit) AS converted, "
    "count(*) FILTER (WHERE on_hand_change IS NOT NULL AND on_hand_change_stock_unit IS NULL) "
    "AS unconverted FROM biz.stock_history WHERE ledger = 'Sage inventory history' "
    "AND product_handle IS NOT NULL GROUP BY 1) h "
    "FULL JOIN (SELECT product_handle, sum(on_hand) AS on_hand FROM biz.item_stock_by_location "
    "WHERE product_handle IS NOT NULL GROUP BY 1) s USING (product_handle)) x GROUP BY 1")
STOCK_CAUSES = {
    "unit_not_convertible": "a history line's unit is blank or has no Sage conversion to the "
                            "stocking unit",
    "no_on_hand_record": "history nets to a quantity but Sage holds no stock record for the item",
    "opening_balance_before_history": "on hand exceeds the history (stock that predates it)",
    "history_exceeds_on_hand": "the history exceeds on hand (moves out the history does not hold)",
}


@check("stock_reconcile", "Sage stock history adds up to on hand, per item, in the stocking unit")
def stock_reconcile(ctx: Ctx):
    """Every Sage item: its history lines restated in the stocking unit against its on hand.
    The items that do not add up, counted by cause, are information (about 229 are permanent:
    stock that predates the history), not a difference that can never close: each cause is a
    standing disagreement whose share the nightly run tracks (``Ctx.disagreements``), and the
    alarm breaches only when a cause's share rises against the last earlier day
    (``ops_alarms_numbers.disagreement_worse``)."""
    rows = ctx.db.q(STOCK_RECONCILE_SQL)
    if not rows:
        raise Unreadable("no Sage stock history or on hand in the views")
    found = {str(cause): int(n) for cause, n in rows}
    total = sum(found.values())
    for cause, said in STOCK_CAUSES.items():
        ctx.disagreements[f"stock_{cause}"] = {"noun": "item", "says": said,
                                               "count": found.get(cause, 0), "of": total}
    bad = {c: n for c, n in found.items() if c != "reconciles"}
    detail = "; ".join(f"{n} {c}: {STOCK_CAUSES.get(c, c)}" for c, n in sorted(bad.items()))
    yield Result("stock_reconcile", "Items whose Sage stock history does not add up to on hand",
                 "database", "count", MATCH, sum(bad.values()), sum(bad.values()),
                 (f"information, not a difference: {sum(bad.values())} of {total} items: "
                  + detail) if bad else "")
