"""What a draft quote is built from: the records that state a customer, a product, what it is
made of, what each input cost, what the customer paid, and the exchange rate
(``operating.quote_draft`` computes; this module only reads).

Every read is one statement over the business views by their bare names, run through ``q``
(``q(sql, params) -> list of dict rows``). The app runs ``q`` inside the reader's own door
(``ontology_tools_sql.scoped_read``: the guarded ``*_sql`` views, the reader's classes and
markings), so a row the reader may not read never arrives and a finance-marked cell (a cost,
a price) arrives as NULL with its column named in ``withheld``: the draft then says the cost
is withheld, never 0. Nothing here is cut: every row a read selects is returned (Guardrail 1);
each read is keyed by an exact code, so it is small.

Sources, each by what the record itself says (never by its name's shape):

* **Customer**: ``customers`` by exact code (``customer_code`` or one of ``codes``), else by
  name; two or more name matches are returned as candidates, never one picked.
* **Product**: the ERP item (``products`` by exact ``item_code``), its Sage units of measure
  (``ItemUnitOfMeasure`` records: each unit's conversion to the stocking unit), and the
  FileMaker finished product that names it as its ``erp_code`` (standard cost, units per box,
  bulk). Several FileMaker products naming one item: all are returned.
* **What it is made of**: the newest realized manufacturing order of that finished product
  (``assembly_orders`` + its ``AssemblyOrderComponent`` records): each component's item, its
  quantity per unit, the price FileMaker carried on the order, and the component's own record
  source (bulk, packaging or raw material, as the record is typed).
* **What each input cost**: every purchase order line of the item (``purchase_order_lines``
  with its header's order date), test lines excluded because they are test data.
* **What it cost the books**: the item's invoice lines with a booked cost (``sales_invoice_lines``),
  test lines excluded as on purchase order lines.
* **What the customer paid**: the customer's invoice lines for the item.
* **What another customer pays** (``price_like``: the customer whose prices the quote follows):
  that customer's invoice lines for the item, by the same identity rules as the customer.
* **Exchange rate**: the newest dated USD rate in Business Central's exchange-rate table and the
  rate Sage posted on its newest USD invoice.
* **What the customer's document prints** (``customer_documents``: the header, the charge
  and tax lines): the customer's row (its code, salesperson, currency and the address and
  tax group the records state) and every one of its Sage invoices with its lines, whole
  rows as the views hold them (``to_jsonb``: a column the served view does not hold yet is
  absent, never an error), test records left out; ``quote_draft.document_header`` and
  ``charge_rule`` read them.
* **A cost someone adds** (freight, a supplier's quote): the row its handle names in
  ``freight_bills``, ``quotes``, ``purchase_order_lines`` or ``supplier_invoices``, so the amount
  in the draft is the record's.

Evidence label: ``isolated-fixture`` (``operating/tests/test_quote_draft.py``); the three real
quotes were read on the store, see the commit message.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Sequence

from operating.measures import test_record_sql
from operating.pg import copies_sql

Q = Callable[[str, Mapping[str, Any]], list]

# the record sources FileMaker's components come from, by what the record is
COMPONENT_ROLE = {"portal.fm_bulk_product": "fill", "portal.fm_packaging": "packaging",
                  "portal.fm_raw_material": "raw_material"}


def _rows(q: Q, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(r) for r in q(sql, params)]


def customers(q: Q, text: str) -> dict[str, Any]:
    """``{"match": row}`` for an exact code, or for one name match; ``{"candidates": rows}``
    for several; ``{"none": True}`` for none. Identity is never guessed between two."""
    t = " ".join(str(text or "").split())
    if not t:
        return {"none": True}
    cols = ("name, customer_code, codes, currency, email, contact_person, salesperson, "
            "party_id, source_systems, handle")
    exact = _rows(q, f"SELECT {cols} FROM customers WHERE upper(customer_code) = upper(%(t)s) "
                     "OR EXISTS (SELECT 1 FROM unnest(string_to_array(coalesce(codes, ''), ', ')) "
                     "c WHERE upper(split_part(c, ':', 2)) = upper(%(t)s)) ORDER BY customer_code",
                  {"t": t})
    if len(exact) == 1:
        return {"match": exact[0]}
    if len(exact) > 1:
        return {"candidates": exact}
    named = _rows(q, f"SELECT {cols} FROM customers WHERE name ILIKE %(p)s ORDER BY name, "
                     "customer_code", {"p": f"%{t}%"})
    if len(named) == 1:
        return {"match": named[0]}
    return {"candidates": named} if named else {"none": True}


def products(q: Q, text: str) -> dict[str, Any]:
    """Like ``customers``: an exact item code, else the name's matches as candidates."""
    t = " ".join(str(text or "").split())
    if not t:
        return {"none": True}
    cols = "name, item_code, item_type, category, uom, source_systems, handle"
    exact = _rows(q, f"SELECT {cols} FROM products WHERE upper(item_code) = upper(%(t)s) "
                     "ORDER BY source_systems", {"t": t})
    if exact:
        # one item code in several systems is one item; the Sage row first (the live ERP)
        exact.sort(key=lambda r: "sage" not in str(r.get("source_systems") or ""))
        return {"match": exact[0], "also": exact[1:]}
    named = _rows(q, f"SELECT {cols} FROM products WHERE name ILIKE %(p)s ORDER BY name, "
                     "item_code", {"p": f"%{t}%"})
    if len(named) == 1:
        return {"match": named[0], "also": []}
    return {"candidates": named} if named else {"none": True}


def units(q: Q, item_code: str) -> list[dict[str, Any]]:
    """Sage's units of measure of an item: ``{"unit", "conversion", "handle"}`` each, the
    conversion to the item's stocking unit as Sage states it."""
    return _rows(q, "SELECT fields->>'unit' AS unit, fields->>'conversion' AS conversion, handle "
                    "FROM records WHERE type = 'ItemUnitOfMeasure' AND label = %(i)s "
                    "AND fields->>'item_number' = %(i)s ORDER BY 1", {"i": item_code})


# The raw relations the quote reads (the catalog's names: ``raw_sources.catalog``); each is read
# through the reader's raw door (``operator_api.quote_api._quote_read`` sets its settings)
FM_PRODUCTS_RELATION = "filemaker.finished_products"   # FileMaker's finished_products copy
BC_RATES_RELATION = "bc.currencyExchangeRates"         # Business Central's rate table
RAW_RELATIONS = (FM_PRODUCTS_RELATION, BC_RATES_RELATION)
FM_PRODUCTS = FM_PRODUCTS_RELATION
BC_RATES = 'bc."currencyExchangeRates"'


def _raw_withheld(q: Q, relation: str, row: Mapping[str, Any], columns: Sequence[str]
                  ) -> list[str]:
    """The ``columns`` of ``row`` (a row of the raw relation ``relation``) the reader's door
    withheld: those of ``q.raw_masked[relation]`` (the columns this reader's held markings hide,
    decided with its raw door: ``SqlTool.raw_door``; none for a reader who holds every marking)
    whose cell arrived NULL. No ``raw_masked`` on ``q``: none are named."""
    masked = (getattr(q, "raw_masked", None) or {}).get(relation) or ()
    return sorted(c for c in columns if c in masked and row.get(c) is None)


def _handle(relation: str, row: Mapping[str, Any]) -> Optional[str]:
    """The record key of a raw row (``raw_sources.source_key``: the citation form, no version)."""
    from operating.pg import raw_sources
    return raw_sources.source_key(relation, row.get("_key"))


def finished_products(q: Q, item_code: str) -> list[dict[str, Any]]:
    """The FileMaker finished products whose ``erp_code`` is ``item_code`` (or whose own code
    it is), with their standard cost, units per box and bulk. Read from the raw copy of
    FileMaker's ``finished_products`` through the reader's raw door (its cost cells are NULL and
    named in ``withheld`` for a reader without finance)."""
    rows = _rows(q, "SELECT code AS fm_code, name, erp_code, total_cost AS standard_cost, "
                    "units_per_box, bulk_product_id AS bulk_id, status, updated_at, "
                    "_key FROM " + FM_PRODUCTS + " WHERE "
                    "(erp_code = %(i)s OR code = %(i)s) ORDER BY 1, _key", {"i": item_code})
    return [_fm_row(q, r, withheld=True) for r in rows]


def _fm_row(q: Q, r: dict[str, Any], withheld: bool) -> dict[str, Any]:
    out = {k: r.get(k) for k in ("fm_code", "name", "erp_code", "standard_cost", "units_per_box",
                                 "bulk_id", "status")}
    if withheld:
        out["updated_at"] = r.get("updated_at")
    out["handle"] = _handle(FM_PRODUCTS_RELATION, r)
    if withheld:
        out["withheld"] = _raw_withheld(q, FM_PRODUCTS_RELATION,
                                        {"total_cost": r.get("standard_cost")}, ("total_cost",))
    return out


def siblings(q: Q, bulk_id: str) -> list[dict[str, Any]]:
    """Every FileMaker finished product filled from the same bulk: the packaging variants."""
    if not bulk_id:
        return []
    rows = _rows(q, "SELECT code AS fm_code, name, erp_code, total_cost AS standard_cost, "
                    "units_per_box, bulk_product_id AS bulk_id, status, _key FROM "
                    + FM_PRODUCTS + " WHERE bulk_product_id = %(b)s ORDER BY 1, _key",
                 {"b": bulk_id})
    return [_fm_row(q, r, withheld=False) for r in rows]


def bill_of_materials(q: Q, fm_code: str) -> dict[str, Any]:
    """The newest realized manufacturing order of ``fm_code`` (else the newest of any status)
    and its components. ``{"order": row or None, "lines": [...]}``."""
    # an order whose copies state two codes or statuses has neither (none chosen): it sorts
    # after the realized ones, its components are read under every copy's code
    orders = _rows(q, "SELECT order_number, status, scheduled_date, realized_date, "
                      "ordered_pieces, handle, "
                      f"{copies_sql.disagreement('a', 'order_number', 'code')} AS code_disagree, "
                      f"{copies_sql.disagreement('a', 'status', 'status')} AS status_disagree, "
                      "(SELECT array_agg(DISTINCT c ->> 'value') FROM jsonb_array_elements("
                      f"{copies_sql.copies_of('a', 'code')}) c) AS copy_codes "
                      f"FROM assembly_orders a WHERE {copies_sql.one_of('a.item_code', '%(f)s')} "
                      "ORDER BY (status = 'Realized') DESC NULLS LAST, coalesce(realized_date, "
                      "scheduled_date) DESC NULLS LAST, order_number DESC NULLS LAST, handle",
                   {"f": fm_code})
    for order in orders:
        # copies stating two codes: the column joins them ("A / B", no code of its own),
        # so the components are read under every copy's code
        codes = ([order["order_number"]] if order.get("order_number")
                 and not order.get("code_disagree")
                 else [c for c in order.get("copy_codes") or () if c])
        lines = order_components(q, codes) if codes else []
        if lines:
            return {"order": order, "lines": lines, "orders_seen": len(orders)}
    return {"order": None, "lines": [], "orders_seen": len(orders)}


def order_components(q: Q, order_number: str | Sequence[str]) -> list[dict[str, Any]]:
    """The components of one manufacturing order, each with its item: three keyed reads
    (the order's records by code, their component links, the components and their items by
    handle), so each is an index lookup through the reader's door."""
    heads = [r["handle"] for r in _rows(
        q, "SELECT handle FROM records WHERE type = 'AssemblyOrder' AND label = ANY(%(o)s)",
        {"o": [order_number] if isinstance(order_number, str) else list(order_number)})]
    if not heads:
        return []
    comp_handles = [r["from_handle"] for r in _rows(
        q, "SELECT from_handle FROM record_links WHERE to_handle = ANY(%(h)s) AND link_type = "
           "'AssemblyOrderComponent.component_of'", {"h": heads})]
    if not comp_handles:
        return []
    comps = {r["handle"]: r for r in _rows(
        q, "SELECT handle, fields->>'quantity_per_unit' AS qty_per_unit, fields->>'pack_price' "
           "AS order_price, fields->>'planned_quantity' AS planned_quantity, withheld FROM "
           "records WHERE handle = ANY(%(h)s)", {"h": comp_handles})}
    uses = {r["from_handle"]: r["to_handle"] for r in _rows(
        q, "SELECT from_handle, to_handle FROM record_links WHERE from_handle = ANY(%(h)s) AND "
           "link_type = 'AssemblyOrderComponent.uses_item'", {"h": comp_handles})}
    items = {r["handle"]: r for r in _rows(
        q, "SELECT handle, fields->>'code' AS item_code, fields->>'name' AS name, source FROM "
           "records WHERE handle = ANY(%(h)s)", {"h": sorted(set(uses.values()))})} if uses else {}
    out = []
    for h in comp_handles:
        c = comps.get(h)
        if c is None:
            continue
        it = items.get(uses.get(h, ""), {})
        out.append({"line_handle": h, "qty_per_unit": c.get("qty_per_unit"),
                    "order_price": c.get("order_price"),
                    "planned_quantity": c.get("planned_quantity"),
                    "line_withheld": c.get("withheld") or [],
                    "item_code": it.get("item_code"), "name": it.get("name"),
                    "item_source": it.get("source"), "item_handle": it.get("handle"),
                    "role": COMPONENT_ROLE.get(str(it.get("source") or ""), "other")})
    out.sort(key=lambda r: str(r.get("item_code") or ""))
    return out


def item_records(q: Q, code: str) -> Optional[dict[str, Any]]:
    """An item by its exact code across the systems' item records (each record is labelled
    with its code): its name, every record handle, and FileMaker's newest order price for it."""
    rows = _rows(q, "SELECT label, fields->>'name' AS name, source, handle FROM records WHERE "
                    "type = 'Product' AND label = %(c)s ORDER BY source", {"c": code})
    if not rows:
        return None
    current = newest_order_prices(q, [r["handle"] for r in rows])
    best = max(current.values(), key=lambda r: (r["date"], r["order"] or ""), default=None)
    return {"item_code": code, "name": next((r["name"] for r in rows if r.get("name")), code),
            "handle": rows[0]["handle"], "handles": [r["handle"] for r in rows],
            "current": best}


def newest_order_prices(q: Q, item_handles: Sequence[str]) -> dict[str, dict[str, Any]]:
    """For each component item (by its record handle), the price per each FileMaker carried on
    the newest manufacturing order that used it with a price (any product): ``{item_handle:
    {"price", "order", "date", "line_handle"}}``. Every line using the item is read (three
    keyed reads for all items at once); an item no order priced is absent."""
    hs = sorted({h for h in item_handles if h})
    if not hs:
        return {}
    uses = _rows(q, "SELECT from_handle, to_handle FROM record_links WHERE to_handle = "
                    "ANY(%(h)s) AND link_type = 'AssemblyOrderComponent.uses_item'", {"h": hs})
    if not uses:
        return {}
    item_of = {u["from_handle"]: u["to_handle"] for u in uses}
    priced = {r["handle"]: r for r in _rows(
        q, "SELECT handle, fields->>'pack_price' AS price FROM records WHERE handle = "
           "ANY(%(h)s) AND (fields->>'pack_price')::numeric > 0", {"h": sorted(item_of)})}
    if not priced:
        return {}
    order_of = {r["from_handle"]: r["to_handle"] for r in _rows(
        q, "SELECT from_handle, to_handle FROM record_links WHERE from_handle = ANY(%(h)s) AND "
           "link_type = 'AssemblyOrderComponent.component_of'", {"h": sorted(priced)})}
    orders = {r["handle"]: r for r in _rows(
        q, "SELECT handle, label, record_date FROM records WHERE handle = ANY(%(h)s)",
        {"h": sorted(set(order_of.values()))})} if order_of else {}
    best: dict[str, dict[str, Any]] = {}
    for line, row in priced.items():
        order = orders.get(order_of.get(line, ""))
        if order is None:
            continue
        got = {"price": row["price"], "order": order.get("label"),
               "date": str(order.get("record_date") or "")[:10], "line_handle": line}
        item = item_of[line]
        if item not in best or (got["date"], got["order"] or "") > (
                best[item]["date"], best[item]["order"] or ""):
            best[item] = got
    return best


def purchase_lines(q: Q, item_codes: Sequence[str]) -> list[dict[str, Any]]:
    """Every non-test purchase order line of the items, newest order first."""
    codes = sorted({c for c in item_codes if c})
    if not codes:
        return []
    return _rows(q, "SELECT l.item_code, l.po_number, o.order_date, l.supplier, "
                    "l.ordered_quantity, l.received_quantity, l.uom, l.unit_price, "
                    "l.unit_price_currency, l.line_total, l.line_total_currency, l.po_status, "
                    "l.source_systems, l.handle, l.withheld FROM purchase_order_lines l LEFT "
                    "JOIN purchase_orders o ON o.handle = l.po_handle WHERE l.item_code = "
                    "ANY(%(c)s) AND NOT " + test_record_sql("l") + " ORDER BY o.order_date DESC NULLS LAST, "
                    "l.po_number DESC", {"c": codes})


def invoice_lines(q: Q, item_code: str, customer_code: Optional[str] = None
                  ) -> list[dict[str, Any]]:
    """The item's invoice lines with a quantity, newest first; one customer's when named.
    Test lines are left out: they are test data, as on purchase order lines."""
    where = ("item_code = %(i)s AND quantity > 0 AND NOT "
             + test_record_sql("sales_invoice_lines"))
    params: dict[str, Any] = {"i": item_code}
    if customer_code:
        where += " AND customer_code = %(c)s"
        params["c"] = customer_code
    return _rows(q, "SELECT invoice_number, invoice_date, customer, customer_code, quantity, "
                    "quantity_unit, unit_price, unit_price_currency, revenue, revenue_currency, "
                    "cost, cost_currency, invoice_handle, handle, withheld FROM "
                    f"sales_invoice_lines WHERE {where} ORDER BY invoice_date DESC, "
                    "invoice_number DESC", params)


def bc_targets(q: Q, customer_codes: Sequence[str], item_codes: Sequence[str]
               ) -> dict[str, Any]:
    """Business Central's own records of a customer and items: each BC customer whose number
    (``erp_code``) is one of the customer's codes, and each BC item whose code is one of
    ``item_codes``, with the company each lives in (its handle's company id)."""
    def company(handle: Any) -> str:
        parts = str(handle or "").split("/")
        return parts[3] if len(parts) > 4 and str(handle).startswith("bc://") else ""
    custs = _rows(q, "SELECT fields->>'erp_code' AS number, fields->>'name' AS name, "
                     "fields->>'currency' AS currency, fields->>'bc_email' AS email, handle "
                     "FROM records WHERE type = 'Customer' AND system = 'bc' AND "
                     "fields->>'erp_code' = ANY(%(c)s) ORDER BY 1", {"c": list(customer_codes)})
    items = _rows(q, "SELECT fields->>'code' AS number, fields->>'name' AS name, handle FROM "
                     "records WHERE type = 'Product' AND system = 'bc' AND fields->>'code' = "
                     "ANY(%(i)s) ORDER BY 1", {"i": list(item_codes)}) if item_codes else []
    for r in custs + items:
        r["company_id"] = company(r.get("handle"))
    return {"customers": custs, "items": items}


def exchange_rates(q: Q, today: str) -> list[dict[str, Any]]:
    """USD to CAD rates the records state, newest of each source: Business Central's rate
    table (CAD per USD = relational amount / amount) and Sage's posted rate on its newest USD
    invoice. ``{"basis", "rate", "as_of", "handle", "label"}`` each."""
    out: list[dict[str, Any]] = []
    bc = _rows(q, "SELECT \"startingDate\" AS as_of, \"exchangeRateAmount\" AS amount, "
                  "\"relationalExchangeRateAmount\" AS relational, _key FROM " + BC_RATES +
                  " WHERE \"currencyCode\" = 'USD' AND \"startingDate\" <= %(d)s "
                  "ORDER BY \"startingDate\" DESC, _key LIMIT 1", {"d": today})
    for r in bc:
        r["handle"] = _handle(BC_RATES_RELATION, r)
    for r in bc:
        out.append({"basis": "bc_rate_table", "amount": r.get("amount"),
                    "relational": r.get("relational"), "as_of": r.get("as_of"),
                    "handle": r.get("handle"),
                    "label": "Business Central exchange-rate table (USD)"})
    sage = _rows(q, "SELECT invoice_number, invoice_date AS as_of, exchange_rate, handle FROM "
                    "sales_invoices WHERE total_currency = 'USD' AND exchange_rate IS NOT NULL "
                    "AND document_kind = 'invoice' "
                    "AND invoice_date <= %(d)s ORDER BY invoice_date DESC, invoice_number DESC "
                    "LIMIT 1", {"d": today})
    for r in sage:
        out.append({"basis": "sage_posted", "rate": r.get("exchange_rate"),
                    "as_of": r.get("as_of"), "handle": r.get("handle"),
                    "invoice": r.get("invoice_number"),
                    "label": f"Sage posted rate on {r.get('invoice_number')}"})
    return out


# the views a cost someone adds may cite, and the amount and currency columns of each
COST_SOURCES = (
    ("freight_bills", "amount", "amount_currency",
     "bill_number || ' ' || coalesce(carrier, '') || ' ' || coalesce(bill_date::text, '')"),
    ("quotes", "total", "total_currency",
     "coalesce(quote_number, '') || ' ' || coalesce(party, '') || ' ' || "
     "coalesce(quote_date::text, '')"),
    ("purchase_order_lines", "line_total", "line_total_currency",
     "po_number || ' ' || coalesce(supplier, '') || ' ' || coalesce(item_code, '')"),
    ("supplier_invoices", "original_amount", "original_amount_currency",
     "coalesce(document_number, '') || ' ' || coalesce(supplier, '') || ' ' || "
     "coalesce(document_date::text, '')"),
)


def cost_source(q: Q, handle: str) -> Optional[dict[str, Any]]:
    """The record a cost cites, read by its handle from the views a cost may come from:
    ``{"view", "amount", "currency", "label", "handle"}``; None when no view holds it (or the
    reader may not read it)."""
    h = str(handle or "").strip()
    if not h:
        return None
    for view, amount, currency, label in COST_SOURCES:
        got = _rows(q, f"SELECT {amount} AS amount, {currency} AS currency, {label} AS "
                       f"label, handle, withheld FROM {view} WHERE handle = %(h)s", {"h": h})
        if got:
            return {"view": view, **got[0]}
    return None


def variant_option_inputs(q: Q, fm_row: Mapping[str, Any]) -> dict[str, Any]:
    """What one more option needs: its newest order's components, its Sage units and the
    unit it is sold in (its newest invoice line's, else the item's own)."""
    code = str(fm_row.get("erp_code") or "")
    bom = bill_of_materials(q, str(fm_row.get("fm_code") or ""))
    selling = ""
    if code:
        sold = invoice_lines(q, code)
        selling = str((sold[0] if sold else {}).get("quantity_unit") or "")
        if not selling:
            got = products(q, code)
            selling = str((got.get("match") or {}).get("uom") or "")
    return {"bom": bom, "units": units(q, code) if code else [], "selling": selling}


def customer_documents(q: Q, customer: Mapping[str, Any]) -> dict[str, Any]:
    """What the customer's quotation prints besides its items, as the records state it:
    ``customer`` (the customer's own row by its handle), ``invoices`` (every Sage invoice of
    the customer, newest first) and ``lines`` (every line of those invoices), each a whole
    row of the view as a dict (``to_jsonb``: the columns the served view holds; a finance
    cell the reader may not read is NULL and named in ``withheld``). Nothing is cut: a
    customer's invoices are read whole (Guardrail 1)."""
    code = str(customer.get("customer_code") or "")
    handle = str(customer.get("handle") or "")
    own = [r.get("r") for r in _rows(q, "SELECT to_jsonb(c) AS r FROM customers c "
                                        "WHERE c.handle = %(h)s", {"h": handle})] if handle else []
    if not code:
        return {"customer": own[0] if own else None, "invoices": [], "lines": []}
    test = test_record_sql("i")
    invoices = [r.get("r") for r in _rows(
        q, "SELECT to_jsonb(i) AS r FROM sales_invoices i WHERE i.customer_code = %(c)s "
           f"AND i.document_kind = 'invoice' AND NOT {test} "
           "ORDER BY i.invoice_date DESC NULLS LAST, i.invoice_number DESC", {"c": code})]
    test = test_record_sql("l")
    lines = [r.get("r") for r in _rows(
        q, "SELECT to_jsonb(l) AS r FROM sales_invoice_lines l WHERE l.customer_code = %(c)s "
           f"AND l.document_kind = 'invoice' AND NOT {test} "
           "ORDER BY l.invoice_date DESC NULLS LAST, l.invoice_number DESC", {"c": code})]
    return {"customer": own[0] if own else None,
            "invoices": [r for r in invoices if isinstance(r, Mapping)],
            "lines": [r for r in lines if isinstance(r, Mapping)]}


def gather(q: Q, request: Mapping[str, Any], *, today: str) -> dict[str, Any]:
    """Everything ``quote_draft.build`` needs for ``request`` (``customer``, ``product``,
    optional ``options``: more item codes to offer; optional ``price_like``: the customer whose
    invoiced prices the tiers follow), or ``{"ask": ...}`` when the customer, the product or
    the customer to price like is not one record (candidates listed, none picked)."""
    cust = customers(q, request.get("customer", ""))
    if "match" not in cust:
        return {"ask": "customer", "candidates": cust.get("candidates") or [],
                "why": "no customer matches" if cust.get("none") else
                "several customers match: name one by its code"}
    like = None
    if str(request.get("price_like") or "").strip():
        ref = customers(q, str(request.get("price_like")))
        if "match" not in ref:
            return {"ask": "price_like", "candidates": ref.get("candidates") or [],
                    "why": "no customer matches the one to price like" if ref.get("none") else
                    "several customers match the one to price like: name one by its code"}
        like = ref["match"]
    asked_product = " ".join(str(request.get("product") or "").split())
    prod = products(q, asked_product)
    # a Sage item code is the FileMaker product's ERP code; the products view may list that
    # item under the FileMaker code (one item, its systems merged)
    fm_all = finished_products(q, asked_product) if asked_product else []
    if "match" not in prod and fm_all:
        prod = products(q, str(fm_all[0].get("fm_code") or ""))
    if "match" not in prod:
        return {"ask": "product", "candidates": prod.get("candidates") or [],
                "why": "no product matches" if prod.get("none") else
                "several products match: name one by its item code"}
    customer, product = cust["match"], dict(prod["match"])
    if not fm_all:
        fm_all = finished_products(q, str(product.get("item_code") or ""))
    erp = {str(f.get("erp_code") or "") for f in fm_all} - {""}
    if len(erp) > 1:
        return {"ask": "product", "candidates": [{"item_code": e} for e in sorted(erp)],
                "why": "FileMaker products under this code are sold as different items: name "
                       "the item"}
    # the item as Sage sells it: the FileMaker product's ERP code, else the code itself
    item = next(iter(erp)) if erp else str(product.get("item_code") or "")
    product["sage_item"] = item
    boms = {str(f["fm_code"]): bill_of_materials(q, str(f["fm_code"])) for f in fm_all}

    def made(f: Mapping[str, Any]) -> tuple:
        o = boms[str(f["fm_code"])].get("order") or {}
        return (o.get("status") == "Realized", str(o.get("realized_date") or
                                                    o.get("scheduled_date") or ""))
    fm = max(fm_all, key=made) if fm_all else None
    variants: list[dict[str, Any]] = [dict(fm)] if fm else []
    variant_units: dict[str, Any] = {}
    variant_selling: dict[str, str] = {}
    available = siblings(q, str(fm.get("bulk_id") or "")) if fm else []
    asked = [str(c).strip() for c in request.get("options") or [] if str(c).strip()]
    missing = []
    for code in asked:
        hit = next((v for v in available if code.upper() in
                    (str(v.get("erp_code") or "").upper(), str(v.get("fm_code") or "").upper())),
                   None)
        if hit is None:
            missing.append(code)
            continue
        if fm and hit["fm_code"] == fm["fm_code"]:
            continue
        more = variant_option_inputs(q, hit)
        boms[str(hit["fm_code"])] = more["bom"]
        variant_units[str(hit.get("erp_code") or "")] = more["units"]
        variant_selling[str(hit.get("erp_code") or "")] = more["selling"]
        variants.append(dict(hit))
    comps = [ln for f in variants for ln in boms.get(str(f["fm_code"]), {}).get("lines") or []
             if ln.get("role") != "fill"]
    codes = {str(ln.get("item_code") or "") for ln in comps}
    current = newest_order_prices(q, [str(ln.get("item_handle") or "") for ln in comps])
    for ln in comps:
        ln["current"] = current.get(str(ln.get("item_handle") or ""))
    return {"customer": customer, "product": product, "also": prod.get("also") or [],
            "fm": fm, "fm_all": [{"fm_code": f.get("fm_code"), "name": f.get("name"),
                                  "handle": f.get("handle")} for f in fm_all],
            "boms": boms, "variants": variants, "variant_units": variant_units,
            "variant_selling": variant_selling, "options_not_found": missing,
            "variants_available": [{"item_code": v.get("erp_code"), "fm_code": v.get("fm_code"),
                                    "name": v.get("name")} for v in available],
            "po_lines": purchase_lines(q, sorted(codes)),
            "units": units(q, item), "invoice_lines": invoice_lines(q, item),
            "customer_lines": invoice_lines(q, item, str(customer.get("customer_code") or "")),
            "price_like": like,
            "price_like_lines": invoice_lines(q, item, str(like.get("customer_code") or ""))
            if like else [],
            "rates": exchange_rates(q, today),
            "documents": customer_documents(q, customer)}


__all__ = ["bc_targets", "customer_documents", "gather", "item_records", "newest_order_prices", "order_components", "variant_option_inputs", "COMPONENT_ROLE", "COST_SOURCES", "bill_of_materials", "cost_source", "customers",
           "exchange_rates", "finished_products", "invoice_lines", "products",
           "purchase_lines", "siblings", "units"]
