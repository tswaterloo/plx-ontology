"""Cross-system question families: the questions pilot people ask across records (a
purchase order's trail, an order's shipment, a lot's origin, revenue by currency, a
customer's open orders and their dates). Each truth is its own SQL over the
curated tables (``biz``), written apart from the Ask's code; nothing names an entity or a value.

Every family names the role that asks it (``Family.role``, one of ``evals.watch.core.ROLES``).
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .core import Family, num, spec
from . import grading_helpers as g

REC = "%(today)s::date - 365"
MONTH = "BETWEEN %(m)s::date AND (%(m)s::date + interval '1 month' - interval '1 day')"


def _po_trail(rows: Sequence[Mapping[str, Any]], params: Mapping[str, Any]) -> dict[str, Any] | None:
    r = g.first(rows)
    if not r or not r["receipts"]:
        return None
    names = [[x] for x in r["receipts"][:6]] + [[x] for x in (r["invoices"] or [])[:6]]
    return spec("the PO's receipts (numbers, last date) and supplier invoices", names=names,
                min_names=min(len(names), 2), dates=[r["last_received"]], date_tol_days=1)


def _so_shipped(rows: Sequence[Mapping[str, Any]], params: Mapping[str, Any]) -> dict[str, Any] | None:
    r = g.first(rows)
    if not r or not r["first_ship"]:
        return None
    return spec("the order's ship date(s) and carrier", dates=[r["first_ship"]], date_tol_days=1,
                names=[[c] for c in (r["carriers"] or [])[:3]], min_names=0)


def _lot_status(rows: Sequence[Mapping[str, Any]], params: Mapping[str, Any]) -> dict[str, Any] | None:
    # biz.lots.receipt_number is blank on every lot (measured 12-02: 0 of 11,066), so a lot is
    # traced to its product and QC state only; the lot -> receipt -> PO trail is a data gap
    r = g.first(rows)
    if not r or not r["product"] or not r["qc_status"]:
        return None
    return spec("the lot's product and QC status", names=[[r["product"], r["item_code"]] if r["item_code"] else [r["product"]]],
                must_any=g.state_words(r["qc_status"]))


def _revenue_month(rows: Sequence[Mapping[str, Any]], params: Mapping[str, Any]) -> dict[str, Any] | None:
    cur = [r for r in rows if r["cur"] and r["net"] is not None]
    if not cur or len(cur) != len(rows):
        return None
    # net line revenue per currency (the finance definition); the invoices' subtotal is accepted
    # too, and the invoices before the month's credit notes ("how much did we invoice" read as
    # what was billed: the view's document_kind, 12-15 watch)
    return spec("revenue in the month, per currency", numbers=[
        num(r["net"], f"revenue {r['cur']}", alts=[a for a in (r["subtotal"], r.get("invoiced")) if a is not None],
            currency=r["cur"])
        for r in cur], split_ok=True)


def _open_orders(rows: Sequence[Mapping[str, Any]], params: Mapping[str, Any]) -> dict[str, Any] | None:
    r = g.first(rows)
    if not r or not r["n"]:
        return None
    orders = list(r["orders"] or [])
    return spec("the customer's open orders", numbers=[num(r["n"], "open orders")],
                names=[[o] for o in orders[:15]], min_names=min(len(orders), 3), min_numbers=0 if orders else 1)


FAMILIES = [
    Family("x_po_trail", "purchasing", "PurchaseOrder", "multi",
           "SELECT p.po_number, p.supplier, extract(epoch FROM p.order_date) AS w FROM biz.purchase_orders p "
           f"WHERE p.ai_ok AND NOT p.pilot AND p.order_date >= {REC} AND EXISTS (SELECT 1 FROM biz.receipts r "
           "WHERE r.ai_ok AND r.po_number = p.po_number) ORDER BY md5(p.po_number || %(seed)s) LIMIT 4000",
           "SELECT (SELECT array_agg(DISTINCT receipt_number) FROM biz.receipts WHERE ai_ok AND po_number = %(po_number)s) AS receipts, "
           "(SELECT max(received_date) FROM biz.receipts WHERE ai_ok AND po_number = %(po_number)s) AS last_received, "
           "(SELECT array_agg(DISTINCT document_number) FILTER (WHERE document_number IS NOT NULL) FROM biz.supplier_invoices "
           "WHERE ai_ok AND NOT pilot AND po_number = %(po_number)s) AS invoices",
           ("Walk me through PO {po_number}: was it received, when, and has {supplier} invoiced it?",
            "What's the chain of custody on purchase order {po_number}? Receipts and invoices please.",
            "PO {po_number} - received yet? billed?"), _po_trail, role="purchasing"),
    Family("x_so_shipped", "shipping", "Shipment", "multi",
           "SELECT order_number, customer, extract(epoch FROM ship_date) AS w FROM biz.shipments WHERE ai_ok AND NOT pilot "
           f"AND ship_date >= {REC} AND order_number IS NOT NULL ORDER BY md5(order_number || %(seed)s) LIMIT 4000",
           "SELECT min(ship_date) AS first_ship, array_agg(DISTINCT carrier) FILTER (WHERE carrier IS NOT NULL) AS carriers "
           "FROM biz.shipments WHERE ai_ok AND NOT pilot AND order_number = %(order_number)s",
           ("Has order {order_number} for {customer} shipped? When and with which carrier?",
            "When did {customer}'s order {order_number} go out?", "did SO {order_number} ship yet"), _so_shipped, role="customer_service"),
    Family("x_lot_status", "quality", "Lot", "multi",
           "SELECT lot_number, product, extract(epoch FROM coalesce(received_date, expiry_date)) AS w FROM biz.lots WHERE ai_ok "
           "AND product IS NOT NULL AND qc_status IS NOT NULL ORDER BY md5(lot_number || %(seed)s) LIMIT 4000",
           "SELECT product, item_code, qc_status, expiry_date FROM biz.lots WHERE ai_ok AND lot_number = %(lot_number)s",
           ("What is lot {lot_number} and what's its QC status?", "Is lot {lot_number} released? What product is it?",
            "lot {lot_number} - what product, released or on hold, when does it expire?"), _lot_status, role="qc"),
    Family("x_revenue_month", "sales", "SalesInvoiceLine", "sum",
           "SELECT * FROM (SELECT date_trunc('month', invoice_date)::date AS m, to_char(date_trunc('month', invoice_date), 'FMMonth YYYY') AS month, "
           f"count(*) AS w FROM biz.sales_invoices WHERE ai_ok AND NOT pilot AND invoice_date >= {REC} "
           "AND invoice_date < date_trunc('month', %(today)s::date) GROUP BY 1, 2) t ORDER BY md5(%(seed)s || m::text) LIMIT 4000",
           "SELECT l.cur, l.net, i.subtotal, i.invoiced FROM (SELECT revenue_currency AS cur, sum(revenue) AS net FROM biz.sales_invoice_lines "
           f"WHERE ai_ok AND NOT pilot AND invoice_date {MONTH} GROUP BY 1) l LEFT JOIN (SELECT subtotal_currency AS cur, "
           "sum(subtotal) AS subtotal, sum(subtotal) FILTER (WHERE document_kind = 'invoice') AS invoiced "
           f"FROM biz.sales_invoices WHERE ai_ok AND NOT pilot AND invoice_date {MONTH} GROUP BY 1) i "
           "USING (cur)",
           ("What was our revenue in {month}?", "How much did we invoice in {month}, by currency?",
            "revenue {month}?"), _revenue_month, n=12, role="ceo"),
    Family("x_customer_open_orders", "sales", "SalesOrder", "count",
           "SELECT customer_code, customer, count(*) AS w FROM biz.sales_orders WHERE ai_ok AND of_record AND order_type = 'order' "
           "AND status = 'open' AND customer_code IS NOT NULL GROUP BY 1, 2 ORDER BY md5(customer_code || %(seed)s) LIMIT 4000",
           "SELECT count(*) AS n, array_agg(order_number ORDER BY required_date NULLS LAST, order_number) AS orders "
           "FROM biz.sales_orders WHERE ai_ok AND of_record AND order_type = 'order' AND status = 'open' "
           "AND customer_code = %(customer_code)s",
           ("What orders does {customer} have open with us, and when are they due?",
            "open orders for {customer}?", "Where are we on {customer}'s open orders?"), _open_orders, role="customer_service"),
]

