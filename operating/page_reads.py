"""``plx.page``: the named SQL reads a page's numbers come from, run through the one door
``plx.sql`` uses (``operating.ontology_tools_sql.reader_door`` and ``scoped_read``): one
READ ONLY transaction as the NOLOGIN role ``plx_page_reader`` over the person's reader-scoped
views ``<biz schema>_page.<view>``, the reader's scope set as transaction-local settings, the
role and scope re-checked after the read. Rows and cells are scoped inside Postgres (audience
keys, marking sets, hidden documents); this module decides nothing about permissions. Unlike
``plx.sql``'s views these keep Freightcom rows (``ai_ok`` false): the owner's no-AI rule binds
the model's path only, and a person may see them. That is why this is never a model tool.

A page asks for reads by name (``QUERIES``), each with its bound parameters; free SQL is
never accepted here (the model's free SQL goes through ``plx.sql``'s checker). Every read of
one call runs in the same transaction, so a page's numbers agree with each other.

Its own connections: a small pool per store (``PAGE_POOL`` connections, read only), never
the store connection ``plx.sql`` and the rest of the host share under one lock, so a page
never waits behind an Ask's query.

``ids``: the record a returned row's ``handle`` opens (object id and type), read after the
scoped read for those handles only (the row was already shown to this reader), so a page
can link to the record; the guarded views keep their object ids internal.

Not a model tool: it is registered on the host table (``ontology_host.tool_table``) for the
API's page endpoints only, and no agent catalog lists it."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping

from operating import record_lists as _record_lists
from operating.measures import (bc_pilot_sql, exclusions_sql, flagged_sql, left_out_sql,
                                on_alias, pilot_or_test_sql, where_sql)
from operating.pg import stock_reads as _stock_reads
from operating.po_pilot import bc_pilot_po_sql, bc_pilot_record_sql
from operating.pg.order_state import legacy_late_sql

TOOL_NAME = "plx.page"
FILES_STATE = "plx.reader_files_state"   # "" | gate_error | index_error: the files kind failed, said
FILES_OK = "plx.reader_files_ok"   # the linked files this reader's item gate allows (JSON array)
ITEMS_GATE_MOST = 500   # handles one ``items_gate`` call decides (the caller sends the rest next)
MAX_READS = 12
MAX_ROWS = 500
MAX_HANDLES_TEXT = 12000   # a list page's item handles, one per line (100 rows)
MAX_OFFSET = 20000


def _open_po_where(alias: str) -> str:
    """``open_purchase_orders``' rows, for the purchase-order row aliased ``alias``."""
    from operating.governed_truth import governed_where
    return governed_where("open_purchase_orders", alias)


def _bucket(measure: str, parameter: str) -> str:
    """The rows of ``measure`` that its stated exclusion ``parameter`` sorts: left out (off
    by default) or counted in and flagged (on): said beside the count, never added to it."""
    return next(sql for p, sql in (*left_out_sql(measure), *flagged_sql(measure))
                if p["id"] == parameter)
LOCK_MS = 500          # the longest a page read waits for a table lock (then: not ready)
LIVE_FALLBACK = frozenset({"record_page", "plan_section"})   # reads whose page has a live path
PAGE_SECONDS = 15.0     # a page read's statement limit
PAGE_POOL = 16          # connections per store (PLX_PAGE_POOL)
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
POOL_WAIT = 5.0         # seconds a page waits for a free connection, then "busy"


@dataclass(frozen=True)
class Query:
    sql: str                      # over the guarded views (search_path is the door's schema)
    params: tuple[str, ...] = ()  # the bound parameters it takes, all required
    rows: int = 1                 # at most this many rows returned
    with_day: bool = False        # prefixed with the ``d`` CTE of ``as_of`` (``_DAY``)
    workers: int | None = None    # at most this many parallel workers (None: the server's)

    def text(self) -> str:
        return (_DAY + self.sql) if self.with_day else self.sql

    @property
    def raw(self) -> bool:
        """Whether it reads a raw relation (``sql_views.reads_raw``): the page's internal role
        reads it, never a page statement a person wrote or saved."""
        from operating.pg import sql_views
        return sql_views.reads_raw(self.text())


# a customer-side row of the account: the customer's own (``handle``) or any store of the
# chain (``chain``, the table's own roll-up column); '' matches nothing
_CUSTOMER = ("(customer_handle = NULLIF(%(handle)s, '') "
             "OR customer_chain = NULLIF(%(chain)s, ''))")
# ``as_of`` (an ISO day, the business day the page is read for) and the year windows
_DAY = ("WITH d AS (SELECT a.day, date_trunc('year', a.day)::date AS start, "
        "(date_trunc('year', a.day) - interval '1 year')::date AS last_start, "
        "(a.day - interval '1 year')::date AS last_day FROM (SELECT %(as_of)s::date AS day) a) ")
# this year to date, the same days a year before, and the whole of last year
_YEARS_TEMPLATE = (
    "sum({amount}) FILTER (WHERE {day} BETWEEN d.start AND d.day) AS this_year, "
    "count(*) FILTER (WHERE {day} BETWEEN d.start AND d.day AND {hidden}) AS this_year_hidden, "
    "count(*) FILTER (WHERE {day} BETWEEN d.start AND d.day AND {unpriced}) AS this_year_unpriced, "
    "sum({amount}) FILTER (WHERE {day} BETWEEN d.last_start AND d.last_day) "
    "AS last_year_to_date, "
    "count(*) FILTER (WHERE {day} BETWEEN d.last_start AND d.last_day AND {hidden}) "
    "AS last_year_to_date_hidden, "
    "count(*) FILTER (WHERE {day} BETWEEN d.last_start AND d.last_day AND {unpriced}) "
    "AS last_year_to_date_unpriced, "
    "sum({amount}) FILTER (WHERE {day} >= d.last_start AND {day} < d.start) AS last_year, "
    "count(*) FILTER (WHERE {day} >= d.last_start AND {day} < d.start AND {hidden}) "
    "AS last_year_hidden, "
    "count(*) FILTER (WHERE {day} >= d.last_start AND {day} < d.start AND {unpriced}) "
    "AS last_year_unpriced")


def _years_sql(day: str, amount: str, unpriced: str = "false") -> str:
    """The yearly sums of ``amount`` by ``day`` with, per period, the rows whose amount the
    reader may not read (``_hidden``: NULL and not ``unpriced``) and the ``unpriced`` ones (the
    source states no price: NULL, said apart, never as unreadable and never as 0)."""
    return _YEARS_TEMPLATE.format(day=day, amount=amount, unpriced=unpriced,
                                  hidden=f"{amount} IS NULL AND NOT ({unpriced})")


# a party's name as a key: case, punctuation and a trailing note (a parenthesis, "- EFT")
# set aside: "EZ CHEMICALS (EFT)" and "EZ Chemicals" are one key
_NAME_KEY = ("regexp_replace(lower(regexp_replace(regexp_replace({col}, '\\(.*$', ''), "
             "'\\s*-\\s*eft\\y.*$', '', 'i')), '[^a-z0-9]+', '', 'g')")

# an alert rule read only while its last finished run is recent (``alerts.STALE_MINUTES``)
def _fresh() -> str:
    from operating.pg.alerts import STALE_MINUTES
    return (f"rule IN (SELECT r.rule FROM alert_runs r WHERE r.ok_at > now() - "
            f"interval '{int(STALE_MINUTES)} minutes')")


_FRESH = _fresh()


def _impact_top() -> "Query":
    """The open alerts of the rules that state a money impact (``Rule.impact``), the biggest
    first: per alert the sums over its own invoice lines (the topic is
    ``item|unit|currency`` of one customer) in the last window and the one before, the
    rule's own impact expression over them. A rule's window and cost-sanity rule are the
    rule's own (``alerts.PRICE_DAYS``, ``alerts.COST_LOOKS_WRONG_SQL``)."""
    from operating.pg.alerts import COST_LOOKS_WRONG_SQL, PRICE_DAYS, RULES
    cases = " ".join(f"WHEN '{name}' THEN {rule.impact}" for name, rule in RULES.items()
                     if rule.impact)
    days = int(PRICE_DAYS)
    return Query(
        "WITH a AS MATERIALIZED (SELECT rule, kind, record_table, handle, topic, why, since, first_seen "
        "FROM alerts WHERE state = 'open' AND rule = ANY(string_to_array(%(rules)s, ',')) "
        "AND " + _FRESH + "), "
        "pairs AS MATERIALIZED (SELECT DISTINCT handle, topic, split_part(topic, '|', 1) AS item_code "
        "FROM a), "
        "recent_lines AS MATERIALIZED (SELECT l.customer_handle, l.item_code, l.quantity_unit, "
        "l.revenue_currency, l.quantity, l.revenue, l.margin, l.margin_basis, "
        f"l.invoice_date > current_date - {days} AS recent, {COST_LOOKS_WRONG_SQL} AS wrong "
        "FROM sales_invoice_lines l "
        "WHERE NOT " + pilot_or_test_sql("l") + " AND l.quantity > 0 AND l.revenue > 0 AND "
        f"l.invoice_date > current_date - {2 * days} AND l.invoice_date <= current_date "
        "AND l.customer_handle IN (SELECT handle FROM pairs) "
        "AND l.item_code IN (SELECT item_code FROM pairs)), "
        "l AS (SELECT p.handle, p.topic, r.quantity, r.revenue, r.margin, "
        "r.margin_basis, r.revenue_currency AS cur, r.recent, r.wrong "
        "FROM pairs p JOIN recent_lines r ON r.customer_handle = p.handle "
        "AND r.item_code = p.item_code "
        "AND r.item_code || '|' || r.quantity_unit || '|' || r.revenue_currency = p.topic), "
        "s AS MATERIALIZED (SELECT handle, topic, max(cur) AS cur, "
        "sum(-margin) FILTER (WHERE recent AND NOT wrong AND margin_basis IN "
        "('same_currency', 'cost_converted_at_invoice_rate')) AS below, "
        "sum(quantity) FILTER (WHERE recent) AS q, sum(revenue) FILTER (WHERE recent) AS rev, "
        "sum(revenue) FILTER (WHERE NOT recent) / nullif(sum(quantity) FILTER "
        "(WHERE NOT recent), 0) AS prior_price FROM l GROUP BY handle, topic), "
        "t AS (SELECT a.*, s.cur, CASE WHEN s.handle IS NOT NULL THEN CASE a.rule "
        + cases + " END END AS impact FROM a "
        "LEFT JOIN s ON s.handle = a.handle AND s.topic = a.topic), "
        "n AS (SELECT t.*, row_number() OVER (PARTITION BY rule ORDER BY impact DESC NULLS "
        "LAST, since, handle, topic) AS place FROM t) "
        "SELECT rule, kind, record_table, handle, topic, why, since, first_seen, "
        "(SELECT r.label FROM records r WHERE r.handle = n.handle ORDER BY r.record_id "
        "LIMIT 1) AS subject, cur, impact FROM n WHERE place <= %(limit)s "
        "ORDER BY rule, place", ("rules", "limit"), MAX_ROWS)


# Home's "Pricing to review" (owner 12-02: ranked by money at risk and recency, recent sales
# only, per customer, each with what to do): every open alert of the price rules with the
# customer's LAST sale of that item (its day, unit price and unit cost as booked) and the
# rule's own money impact (``Rule.impact``, as ``alerts_impact_top``); only items the customer
# bought within %(days)s days. Grouping and wording are the API's (``home_needs.pricing``).
PRICING_RECENT_DAYS = 30


def _pricing_review() -> "Query":
    from operating.pg.alerts import COST_LOOKS_WRONG_SQL, PRICE_DAYS, RULES
    cases = " ".join(f"WHEN '{name}' THEN {rule.impact}" for name, rule in RULES.items()
                     if rule.impact)
    days = int(PRICE_DAYS)
    return Query(
        "WITH a AS MATERIALIZED (SELECT rule, handle, topic FROM alerts WHERE state = 'open' "
        "AND rule = ANY(string_to_array(%(rules)s, ',')) AND " + _FRESH + "), "
        "pairs AS MATERIALIZED (SELECT DISTINCT handle, topic, split_part(topic, '|', 1) AS "
        "item_code FROM a), "
        "l AS MATERIALIZED (SELECT p.handle, p.topic, r.invoice_date, r.handle AS line, "
        "r.item_name, r.quantity_unit AS unit, r.revenue_currency AS cur, r.quantity, r.revenue, "
        "r.margin, r.margin_basis, r.invoice_date > current_date - " + str(days) + " AS recent, "
        + COST_LOOKS_WRONG_SQL.replace("l.", "r.") + " AS wrong "
        "FROM pairs p JOIN sales_invoice_lines r ON r.customer_handle = p.handle "
        "AND r.item_code = p.item_code AND r.item_code || '|' || r.quantity_unit || '|' || "
        "r.revenue_currency = p.topic WHERE NOT " + pilot_or_test_sql("r") + " AND r.quantity > 0 AND "
        "r.revenue > 0 AND r.invoice_date > current_date - " + str(2 * days) + " AND "
        "r.invoice_date <= current_date), "
        "s AS (SELECT handle, topic, max(cur) AS cur, "
        "sum(-margin) FILTER (WHERE recent AND NOT wrong AND margin_basis IN "
        "('same_currency', 'cost_converted_at_invoice_rate')) AS below, "
        "sum(quantity) FILTER (WHERE recent) AS q, sum(revenue) FILTER (WHERE recent) AS rev, "
        "sum(revenue) FILTER (WHERE NOT recent) / nullif(sum(quantity) FILTER "
        "(WHERE NOT recent), 0) AS prior_price FROM l GROUP BY handle, topic), "
        "last AS (SELECT DISTINCT ON (handle, topic) handle, topic, invoice_date AS last_day, "
        "item_name, unit, round(revenue / quantity, 4) AS last_price, CASE WHEN margin_basis IN "
        "('same_currency', 'cost_converted_at_invoice_rate') AND NOT wrong THEN "
        "round((revenue - margin) / quantity, 4) END AS last_cost FROM l "
        "ORDER BY handle, topic, invoice_date DESC, line DESC) "
        "SELECT a.rule, a.handle, a.topic, "
        "(SELECT c.name FROM customers c WHERE c.handle = a.handle LIMIT 1) AS customer, "
        "last.item_name, last.unit, s.cur, last.last_day, last.last_price, last.last_cost, "
        "round(s.prior_price, 4) AS prior_price, CASE a.rule " + cases + " END AS at_risk "
        "FROM a JOIN last USING (handle, topic) JOIN s USING (handle, topic) "
        "WHERE last.last_day > current_date - %(days)s::int "
        "ORDER BY at_risk DESC NULLS LAST, last.last_day DESC, a.handle, a.topic",
        ("rules", "days"), 2000)


# The typed text, lower-cased, as an expression of the statement's own parameter (never a
# column of a one-row CTE joined to every branch: a CTE read by every branch is materialized,
# and a CTE scan keeps the whole statement in one process; with the parameter each branch is
# its own parallel scan. Live 11-22, the owner's door: 345 ms -> 150-200 ms a search.)
Q = "lower(btrim(%(q)s))"


def _rank(exact: str, prefix: str, name: str | None = None) -> str:
    """0 a number or code equal to the text, 1 a name equal to it, 2 a number or code
    starting with it, 3 a name starting with it, 4 a word of the name starting with it, 5
    a name holding it, 9 no match. ``exact``/``prefix``: SQL tests on ``Q``."""
    out = f"CASE WHEN {exact} THEN 0 "
    if name:
        out += f"WHEN lower(btrim({name})) = {Q} THEN 1 "
    out += f"WHEN {prefix} THEN 2 "
    if name:
        out += (f"WHEN strpos(lower(btrim({name})), {Q}) = 1 THEN 3 "
                f"WHEN strpos(' ' || lower({name}), ' ' || {Q}) > 0 THEN 4 "
                f"WHEN strpos(lower({name}), {Q}) > 0 THEN 5 ")
    return out + "ELSE 9 END"


def _cols(alias: str, view: str) -> list[str]:
    return [f"{alias}.{c}" for c in NUMBER_LEGS[view]]


def _may(prefix: str, name: str) -> str:
    """What every row ``_rank`` ranks below 9 passes (its exact test implies its prefix one;
    each name test implies the name holding the text), tested before the rank: a row
    failing it reads the name lower-cased once, never four times. Same rows."""
    return f"({prefix} OR strpos(lower({name}), {Q}) > 0)"


def _num(col: str) -> tuple[str, str]:
    return f"lower({col}) = {Q}", f"strpos(lower({col}), {Q}) = 1"


_PO_NUM_QUERY = (
    f"(btrim(%(q)s) ~* '^(?:(?:purchase\\s*order|po)\\s*[:#\\-\\s]*)?[0-9]{{2,}}')"
)
_PO_NUM_BARE = (
    f"regexp_replace({Q}, '^(?:purchase\\s*order|po)\\s*[:#\\-\\s]*', '')"
)


def _po_num() -> tuple[str, str]:
    """Match a purchase order by ``po_number`` or ``supplier_po_number`` (e.g. ``5482``,
    ``PO 5482``, ``PO5482``, ``PO-5482`` all match ``PO100414`` / ``PO5482``). Non-numeric
    queries fall back to ``_num('p.po_number')`` so the ``text_pattern_ops`` index is still
    reached for prefix queries like ``SO-1`` or ``PO-1``."""
    base_x, base_p = _num("p.po_number")
    bare = _PO_NUM_BARE
    exact_alt = (
        f"({_PO_NUM_QUERY} AND ("
        f"lower(p.po_number) = ANY(ARRAY[{bare}, 'po' || {bare}, 'po-' || {bare}, 'po ' || {bare}]) "
        f"OR lower(p.supplier_po_number) = ANY(ARRAY[{Q}, {bare}, 'po' || {bare}, 'po-' || {bare}, 'po ' || {bare}])"
        "))"
    )
    prefix_alt = (
        f"({_PO_NUM_QUERY} AND ("
        f"strpos(lower(p.po_number), {bare}) = 1 "
        f"OR strpos(lower(p.po_number), 'po' || {bare}) = 1 "
        f"OR strpos(lower(p.po_number), 'po-' || {bare}) = 1 "
        f"OR strpos(lower(p.supplier_po_number), {Q}) = 1 "
        f"OR strpos(lower(p.supplier_po_number), {bare}) = 1 "
        f"OR strpos(lower(p.supplier_po_number), 'po' || {bare}) = 1 "
        f"OR strpos(lower(p.supplier_po_number), 'po-' || {bare}) = 1"
        "))"
    )
    return f"({base_x} OR {exact_alt})", f"({base_p} OR {prefix_alt})"


# A number leg's rows narrowed first by ranges the guarded views let reach a column's
# ``text_pattern_ops`` index (``~>=~``/``~<~`` are leakproof; ``lower()`` is not, so
# ``lower(col) = q`` alone reads every row). A row the leg can show has ``lower(col)``
# equal to or starting with the typed text ``Q``, so ``col`` starts with a spelling of Q's
# head whose every character lower-cases to Q's: an ASCII letter is itself or its upper
# case (and 'i', 'k' also U+0130, U+212A, the only other characters whose ``lower()`` is
# ASCII under the store's C.UTF-8 ctype, checked over every code point), any other ASCII
# character only itself. The head is Q's first two characters in each case spelling (at
# most 3 x 3 = 9 ranges, usually 4: 'po', 'pO', 'Po', 'PO') followed by the run of
# digits and separators after them; a first character outside ASCII, or an empty text,
# narrows nothing (the leg reads every row, as before). The tests that rank a row are
# unchanged, so the rows are the same; a table without the index reads as before.
_C1, _C2 = f"substr({Q}, 1, 1)", f"substr({Q}, 2, 1)"
_ASCII = "ascii({}) BETWEEN 1 AND 127"


def _spellings(c: str) -> tuple[tuple[str, str], ...]:
    """(spelling, when it is one of its own) of a character of ``Q``: itself; its upper
    case when that differs; U+0130 / U+212A for 'i' / 'k'."""
    return ((c, "true"), (f"upper({c})", f"upper({c}) <> {c}"),
            (f"(CASE {c} WHEN 'i' THEN chr(304) ELSE chr(8490) END)", f"{c} IN ('i', 'k')"))


def _heads() -> str:
    """One row (``k``) of the narrowing's inputs: ``k.on_``, the heads ``k.h0``..``h8``
    and whether each is a spelling of its own (``k.g0``..``g8``; a repeat is left out).
    Joined as a FROM-less subquery, it is flattened into the leg and its expressions,
    of the statement's parameter only, fold to constants for the plan: an arm whose
    ``g`` is false drops out of it."""
    two = _ASCII.format(_C2)
    rest = (f"(CASE WHEN {two} THEN coalesce(substring(substr({Q}, 3) "
            "from '^[0-9 ./_#-]*'), '') ELSE '' END)")
    cols = [f"{_ASCII.format(_C1)} AS on_"]
    n = 0
    for a, ga in _spellings(_C1):
        for b, gb in _spellings(_C2):
            cols.append(f"(CASE WHEN {_ASCII.format(_C1)} THEN {a} || (CASE WHEN {two} THEN "
                        f"{b} ELSE '' END) || {rest} ELSE '' END) AS h{n}")
            cols.append(f"({ga} AND {'true' if gb == 'true' else f'{two} AND {gb}'}) AS g{n}")
            n += 1
    return f"(SELECT {', '.join(cols)}) k"


_HEADS = _heads()


def _narrow(*cols: str) -> str:
    """True for a row whose ``cols`` (any) start with one of ``k``'s heads (``k.on_``
    false: every row). The upper bound is the head with its last character's successor:
    exactly the strings starting with the head, bytewise (UTF-8 keeps code point order)."""
    arms = [f"(k.g{n} AND {c} ~>=~ k.h{n} AND {c} ~<~ (left(k.h{n}, -1) || "
            f"chr(ascii(right(k.h{n}, 1)) + 1)))" for c in cols for n in range(9)]
    return f"(NOT k.on_ OR {' OR '.join(arms)})"


def _codes(code: str, codes: str) -> tuple[str, str]:
    """A party's own code or any system's code in ``codes`` ('sage:A1, bc:A1')."""
    c = f"COALESCE({code}, '')"
    cs = f"COALESCE({codes}, '')"
    return (f"(lower({c}) = {Q} OR strpos(lower({cs}) || ',', ':' || {Q} || ',') > 0)",
            f"(strpos(lower({c}), {Q}) = 1 OR strpos(lower({cs}), ':' || {Q}) > 0)")


# Record kinds found by their own number through the guarded ``records`` view (a document's
# label is its number, with or without the kind in front: "Receipt RCP10002648", "BC doc
# S-SHPT102001", a lot's "S220001"). Sales and supplier invoices are read from their own
# views, whose number columns are typed; every kind here is one record page (``object_url``).
NUMBERED_RECORDS = {"shipment": "Shipment", "receipt": "Receipt", "lot": "Lot",
                    "credit_note": "SalesCreditMemo",
                    "purchase_credit_note": "PurchaseCreditMemo",
                    "purchase_invoice": "PurchaseInvoice"}
# Label prefixes ``generic_records`` writes before a record's number (its own kind word,
# ``BC doc`` for BC document numbers, ``Invoice`` for vendor invoice numbers).
_NUMBERED_PREFIXES = {
    "Shipment": ("Shipment", "BC doc"),
    "Receipt": ("Receipt", "BC doc"),
    "Lot": ("Lot",),
    "SalesCreditMemo": ("SalesCreditMemo", "Credit Memo", "Credit Note", "BC doc"),
    "PurchaseCreditMemo": ("PurchaseCreditMemo", "Credit Memo", "Credit Note", "BC doc"),
    "PurchaseInvoice": ("PurchaseInvoice", "Invoice", "BC doc"),
}
# Search kinds whose results open the record page the Ask opens (the record's object), not
# an account or order page.
OBJECT_KINDS = ("product", "batch", "assembly_order", "sales_invoice", "supplier_invoice", *NUMBERED_RECORDS)


def _label_number(prefixes: tuple[str, ...] | str) -> tuple[str, str]:
    """A record's label read as its number, by the operators the guarded view lets reach
    an index (``texteq``, ``text_pattern_ge``/``lt``: leakproof; ``lower()`` is not): the
    label is the number or a known prefix word and the number, spelt as typed, upper or
    lower case. Exact is equality with one of those, a prefix a range over them."""
    # the typed text as the statement's own parameters (constants to the planner), never a
    # column of ``k``: only then does the guarded view let the test reach the index
    words = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
    base = ["btrim(%(q)s)", "upper(btrim(%(q)s))", "lower(btrim(%(q)s))"]
    forms = list(base)
    for word in words:
        forms += [f"('{word} ' || {f})" for f in base]
    exact = f"r.label = ANY(ARRAY[{', '.join(forms)}])"
    ranges = " OR ".join(f"(r.label ~>=~ {f} AND r.label ~<~ ({f} || chr(1114111)))"
                         for f in forms)
    return exact, f"({ranges})"


# The legs found by number only, and the number columns each is narrowed by (``_narrow``).
NUMBER_LEGS = {"sales_orders": ("order_number", "customer_po"), "purchase_orders": ("po_number",),
               "batches": ("batch_code", "lot_number"),
               "assembly_orders": ("order_number", "batch_code"),
               "sales_invoices": ("invoice_number", "customer_po"),
               "supplier_invoices": ("document_number",)}


def _find_sql() -> str:
    """One ranked list over every kind of record: parties and products by name or any
    system's code, orders, POs, invoices, supplier invoices and batches by number (never
    by their party's name, so a name finds the party once), and shipments, receipts, lots,
    credit notes by the number their label carries (guarded ``records`` view). A chain (two
    or more accounts under one chain) is one result. Exact numbers rank first across kinds;
    a BC pilot row ranks after a system-of-record row of the same rank (``po_pilot``'s one
    rule). No ``LIKE``: the text is never a pattern."""
    cx, cp = _codes("c.customer_code", "c.codes")
    sx, sp = _codes("s.supplier_code", "s.codes")
    ox, op_ = _num("o.order_number")
    cpx, cpp = _num("o.customer_po")
    px, pp = _po_num()
    po_title = (
        "CASE WHEN NULLIF(btrim(COALESCE(p.supplier_po_number, '')), '') IS NOT NULL "
        "AND lower(btrim(p.supplier_po_number)) <> lower(btrim(COALESCE(p.po_number, ''))) "
        "THEN COALESCE(p.po_number, p.supplier_po_number) || ' (' || btrim(p.supplier_po_number) || ')' "
        "ELSE COALESCE(p.po_number, p.supplier_po_number) END"
    )
    ix, ip = _num("i.item_code")
    bx, bp = _num("b.batch_code")
    lx, lp = _num("b.lot_number")
    ax, ap = _num("ao.order_number")
    abx, abp = _num("ao.batch_code")
    vx, vp = _num("v.invoice_number")
    vcx, vcp = _num("v.customer_po")
    dx, dp = _num("d.document_number")
    no = "false"
    is_batch_kw = f"({Q} IN ('batch', 'batches'))"
    is_inv_kw = f"({Q} IN ('invoice', 'invoices'))"
    is_ao_kw = f"({Q} IN ('assembly', 'assembly order', 'assembly orders'))"
    parts = [
        ("customer", "c.handle", "c.name", "c.customer_code", "c.chain", "c.currency", "NULL::bigint",
         _rank(cx, cp, "c.name"), no, f"customers c WHERE {_may(cp, 'c.name')}"),
        ("chain", "NULL::text", "g.chain", "g.chain_code", "NULL::text", "NULL::text", "g.n",
         _rank(f"lower(g.chain_code) = {Q}", f"strpos(lower(g.chain_code), {Q}) = 1", "g.chain"),
         no, "(SELECT chain, chain_code, count(*) AS n FROM customers WHERE chain IS NOT NULL "
         "GROUP BY 1, 2 HAVING count(*) > 1) g WHERE "
         f"{_may(f'strpos(lower(g.chain_code), {Q}) = 1', 'g.chain')}"),
        ("supplier", "s.handle", "s.name", "s.supplier_code",
         "concat_ws('|', COALESCE(s.source_systems, ''), COALESCE(s.currency, ''), "
         "COALESCE(s.blocked, ''))",
         "s.status", "NULL::bigint",
         _rank(sx, sp, "s.name"), no, f"suppliers s WHERE {_may(sp, 's.name')}"),
        ("staff", "COALESCE(st.handle, st.person_id)", "st.name", "st.email",
         "concat_ws(' · ', NULLIF(btrim(COALESCE(st.title, '')), ''), "
         "NULLIF(btrim(COALESCE(st.department, '')), ''))",
         "st.person_id", "NULL::bigint",
         _rank(f"lower(COALESCE(st.email, '')) = {Q}",
               f"strpos(lower(COALESCE(st.email, '')), {Q}) = 1", "st.name"),
         no,
         f"staff st WHERE {_may(f'strpos(lower(COALESCE(st.email, \'\')), {Q}) = 1', 'st.name')}"),
        ("sales_order", "o.handle", "o.order_number", "o.customer_po", "o.customer", "o.status",
         "NULL::bigint", f"LEAST({_rank(ox, op_)}, CASE WHEN {cpx} THEN 2 ELSE 9 END)",
         no, f"sales_orders o, {_HEADS} WHERE {_narrow(*_cols('o', 'sales_orders'))}"),
        ("purchase_order", "p.handle", po_title, "p.vendor_number", "p.supplier", "p.status",
         "NULL::bigint", _rank(px, pp), bc_pilot_po_sql("p"),
         f"purchase_orders p, {_HEADS} WHERE ({_PO_NUM_QUERY} OR {_narrow(*_cols('p', 'purchase_orders'))})"),
        # an item its system blocks (BC's duplicate placeholders "[DUP-AUTOSEQ ...]" are
        # all blocked) is found by its exact code only, never among the name matches
        ("product", "i.handle", "i.name", "i.item_code", "i.category", "i.active", "NULL::bigint",
         _rank(ix, ip, "i.name"), no, f"products i WHERE {_may(ip, 'i.name')} AND "
         f"(lower(COALESCE(i.blocked, '')) NOT IN ('true', 'yes', '1') OR {ix})"),
        ("batch", "b.handle", "b.batch_code", "b.lot_number", "b.product", "b.status", "NULL::bigint",
         f"CASE WHEN {is_batch_kw} THEN 3 ELSE LEAST({_rank(bx, bp)}, {_rank(lx, lp)}) END", no,
         f"((SELECT b.* FROM batches b, {_HEADS} "
         f"WHERE {_narrow(*_cols('b', 'batches'))}) "
         f"UNION ALL "
         f"(SELECT b.* FROM batches b WHERE {is_batch_kw} AND b.batch_code IS NOT NULL "
         f"ORDER BY b.scheduled_date DESC NULLS LAST, b.batch_code DESC LIMIT 20)) b"),
        ("assembly_order", "ao.handle", "ao.order_number", "ao.batch_code", "ao.product", "ao.status", "NULL::bigint",
         f"CASE WHEN {is_ao_kw} THEN 3 ELSE LEAST({_rank(ax, ap)}, CASE WHEN {abx} THEN 2 WHEN {abp} THEN 4 ELSE 9 END) END", no,
         f"((SELECT ao.* FROM assembly_orders ao, {_HEADS} "
         f"WHERE {_narrow(*_cols('ao', 'assembly_orders'))}) "
         f"UNION ALL "
         f"(SELECT ao.* FROM assembly_orders ao WHERE {is_ao_kw} AND ao.order_number IS NOT NULL "
         f"ORDER BY ao.scheduled_date DESC NULLS LAST, ao.order_number DESC LIMIT 20)) ao"),
        ("sales_invoice", "v.handle", "v.invoice_number", "v.customer_po", "v.customer",
         "v.status", "NULL::bigint",
         f"CASE WHEN {is_inv_kw} AND COALESCE(v.invoice_number, '') !~* '(TEST|UAT)' THEN 3 "
         f"ELSE LEAST({_rank(vx, vp)}, CASE WHEN {vcx} THEN 2 ELSE 9 END) END",
         bc_pilot_sql("v"),
         f"((SELECT v.* FROM sales_invoices v, {_HEADS} "
         f"WHERE {_narrow(*_cols('v', 'sales_invoices'))}) "
         f"UNION ALL "
         f"(SELECT v.* FROM sales_invoices v WHERE {is_inv_kw} "
         f"AND NOT {pilot_or_test_sql('v')} "
         f"ORDER BY v.invoice_date DESC NULLS LAST, v.invoice_number DESC LIMIT 20)) v"),
        ("supplier_invoice", "d.handle", "d.document_number", "d.po_number", "d.supplier",
         "d.document_type", "NULL::bigint", _rank(dx, dp), bc_pilot_sql("d"),
         f"supplier_invoices d, {_HEADS} WHERE {_narrow(*_cols('d', 'supplier_invoices'))}"),
    ]
    for kind, type_ in NUMBERED_RECORDS.items():
        rx, rp = _label_number(_NUMBERED_PREFIXES.get(type_, (type_,)))
        parts.append((kind, "r.handle", "r.label", "r.system", "r.type", "NULL::text",
                      "NULL::bigint", _rank(rx, rp), bc_pilot_record_sql("r.system"),
                      f"(SELECT * FROM records WHERE type = '{type_}' AND ({rx.replace('r.', '')} OR "
                      f"{rp.replace('r.', '')})) r"))
    union = " UNION ALL ".join(
        f"SELECT * FROM (SELECT '{kind}' AS kind, {h} AS handle, {t} AS title, {c} AS code, "
        f"{ctx} AS context, {st} AS status, {n} AS members, {r} AS rank, {pilot} AS pilot "
        f"FROM {frm}) x WHERE rank < 9"
        for kind, h, t, c, ctx, st, n, r, pilot, frm in parts)
    # under two characters: no result (``search`` asks for none; the statement holds it too)
    return (f"SELECT kind, handle, title, code, context, status, members, rank FROM ({union}) "
            "hit WHERE length(btrim(%(q)s)) >= 2 "
            "ORDER BY (COALESCE(title, '') ~* '(INVOICETEST|[-_ ]UAT\\y|\\yUAT[-_ ]|TEST#)'), "
            "rank, pilot, CASE kind WHEN 'chain' THEN 0 WHEN 'customer' THEN 1 "
            "WHEN 'staff' THEN 2 WHEN 'supplier' THEN 3 WHEN 'purchase_order' THEN 4 "
            "WHEN 'sales_order' THEN 4 WHEN 'sales_invoice' THEN 4 WHEN 'batch' THEN 4 "
            "WHEN 'assembly_order' THEN 4 ELSE 5 END, length(title), title, handle "
            "LIMIT %(limit)s")


FIND_SQL = _find_sql()

# A name spelt close to what was typed ("Croda" typed "Crodda"), asked only when ``find`` found
# nothing: parties, staff and products whose name is close by pg_trgm (``public.``: the page role's
# search path holds no extension schema). A short word needs the whole name close (a four-letter
# typo is a word of many other names); a longer one may be a close word inside the name. Rank 6
# so the result reads as a close spelling, never an exact find.
_WHOLE = "public.similarity(lower({n}), lower(btrim(%(q)s)))"
_WORD = "public.word_similarity(lower(btrim(%(q)s)), lower({n}))"
FIND_NEAR_SQL = (
    "SELECT kind, handle, title, code, context, status, members, rank FROM ("
    "SELECT *, row_number() OVER (PARTITION BY kind, lower(title) ORDER BY title, code, handle) "
    "AS same FROM (SELECT kind, handle, title, code, context, status, members, 6 AS rank, "
    "whole, word FROM ("
    + " UNION ALL ".join(
        f"SELECT '{kind}' AS kind, {h} AS handle, {n} AS title, {c} AS code, {ctx} AS context, "
        f"{st} AS status, NULL::bigint AS members, {_WHOLE.format(n=n)} AS whole, "
        f"{_WORD.format(n=n)} AS word FROM {frm}"
        for kind, h, n, c, ctx, st, frm in (
            ("customer", "handle", "name", "customer_code", "chain", "currency", "customers"),
            ("staff", "COALESCE(handle, person_id)", "name", "email",
             "concat_ws(' · ', NULLIF(btrim(COALESCE(title, '')), ''), "
             "NULLIF(btrim(COALESCE(department, '')), ''))", "NULL::text", "staff"),
            ("supplier", "handle", "name", "supplier_code",
             "concat_ws('|', COALESCE(source_systems, ''), COALESCE(currency, ''), "
             "COALESCE(blocked, ''))", "NULL::text", "suppliers"),
            ("product", "handle", "name", "item_code", "category", "NULL::text", "products")))
    + ") near WHERE length(btrim(%(q)s)) >= 4 AND (whole >= 0.3 OR (length(btrim(%(q)s)) >= 5 "
    "AND word >= 0.6))) hit) numbered WHERE same <= 2 "   # a name many records share: two of them
    "ORDER BY greatest(whole, word) DESC, length(title), title, handle LIMIT %(limit)s")


# ---- late purchase orders: closed by a person, and "probably closed or missed in the data" ----
# A person's close (``assist.po_closures``, newest row per order) arrives as the ``closed`` read
# parameter (order handles, one per line): a closed order is in no late list and no late count.
# A late order is STALE (its own group, counted, never hidden) when it is later than the longest
# time any closed order was ever given to arrive (requested date minus order date over the closed
# orders of this same view: measured 11-24, 60 closed orders with both dates, longest 45 days),
# AND nothing shows it alive since its needed-by date: no receipt linked to it, no mail or Teams post
# naming it dated on or after that date, and no change to its own record after it was first seen.
# The two lists are exact complements, so every order is in exactly one.
CLOSED = "NOT (p.handle = ANY(string_to_array(%(closed)s, E'\\n')))"
# Multi-year unclosed legacy ERP purchase orders (e.g. 2016-2022 artifacts over 365 days past
# their requested/order date) are folded into stale rather than polluting active operational
# queues, while remaining searchable in Records and Ask. Sales orders: the late_orders measure
# counts only orders whose open_state is live (order_state.open_state); a table built before
# that rule keeps the same 365-day cut (order_state.legacy_late_sql).
LEGACY_ZOMBIE_DAYS = 365
LEGACY_PO = (
    f"(p.days_late > {LEGACY_ZOMBIE_DAYS} "
    f"AND COALESCE(p.requested_date, p.order_date) < CURRENT_DATE - {LEGACY_ZOMBIE_DAYS})"
)
LEGACY_ORDER = legacy_late_sql("sales_orders", "CURRENT_DATE", LEGACY_ZOMBIE_DAYS)
# the part of "no sign of life" the door can read: later than the longest lead, no receipt linked,
# no change to the order's own record after it was first seen and after its needed-by date.
# Mail and Teams are not in the door (no person-page view of them): the API reads their content-free
# index (``record_comms``) for these candidates and passes back the ones a message names after
# the needed-by date as ``alive`` (``operator_api.po_closing``).
STALE_CORE = (
    "p.days_late > (SELECT max(c.requested_date - c.order_date) FROM purchase_orders c WHERE "
    "c.status = 'closed' AND c.requested_date >= c.order_date) "
    "AND NOT EXISTS (SELECT 1 FROM record_links l WHERE l.link_type = 'Receipt.receives' "
    "AND l.to_handle = p.handle) "
    # the order's own records are fenced (OFFSET 0) to the handle first: over the guarded
    # ``records`` view (security_barrier) the date cast is not leakproof, so unfenced Postgres
    # turned this into an anti-join scanning all of ``records`` (30.8 s through the door,
    # 12-06); fenced, each order reads its records by the handle index (21 ms)
    "AND NOT EXISTS (SELECT 1 FROM (SELECT r.changed_at, r.first_seen FROM records r "
    "WHERE r.handle = p.handle OFFSET 0) r WHERE r.changed_at IS DISTINCT FROM r.first_seen "
    "AND r.changed_at::timestamptz::date > p.requested_date)")
STALE = ("(" + LEGACY_PO + " OR (" + STALE_CORE + " AND NOT (p.handle = ANY(string_to_array(%(alive)s, E'\\n')))))")
_NOT_CLOSED = CLOSED.replace("p.handle", "handle")   # an alert on a closed order is no open item
_PO_FALLBACK_AMOUNT = (
    "CASE WHEN (p.total IS NULL OR p.total = 0 OR p.total_currency IS NULL) "
    "AND NOT ('total' = ANY(COALESCE(p.withheld, ARRAY[]::text[]))) "
    "AND NOT ('lines_total' = ANY(COALESCE(p.withheld, ARRAY[]::text[]))) THEN "
    "COALESCE((to_jsonb(p) ->> 'lines_total')::numeric, "
    "(SELECT CASE WHEN count(*) > 0 AND count(DISTINCT l.line_total_currency) = 1 "
    "AND bool_and(l.line_total IS NOT NULL) THEN sum(l.line_total) END "
    "FROM purchase_order_lines l WHERE l.po_handle = p.handle)) "
    "ELSE (to_jsonb(p) ->> 'lines_total')::numeric END AS lines_total, "
    "CASE WHEN (p.total IS NULL OR p.total = 0 OR p.total_currency IS NULL) "
    "AND NOT ('total' = ANY(COALESCE(p.withheld, ARRAY[]::text[]))) "
    "AND NOT ('lines_total' = ANY(COALESCE(p.withheld, ARRAY[]::text[]))) THEN "
    "COALESCE(to_jsonb(p) ->> 'lines_total_currency', "
    "(SELECT CASE WHEN count(*) > 0 AND count(DISTINCT l.line_total_currency) = 1 "
    "AND bool_and(l.line_total IS NOT NULL) THEN min(l.line_total_currency) END "
    "FROM purchase_order_lines l WHERE l.po_handle = p.handle)) "
    "ELSE to_jsonb(p) ->> 'lines_total_currency' END AS lines_total_currency"
)
# What is still to receive, from the lines the guarded ``purchase_order_lines`` view shows (one
# definition for the late list, Home and the Ask): a line is open when its ordered quantity
# exceeds what is received (none received is 0). Its open value is its own stated ``line_total``
# prorated by unreceived over ordered quantity (a line priced per lot, per tonne or per kilo
# states its total in the same unit as its price, so this holds for any price basis); only a
# line with no stated total (none or 0) falls back to unreceived quantity x unit price. Values
# are in the line's own currency and summed only when every priced open line is in one currency;
# an open line with neither total nor price is counted, never valued. ``open_basis_differs``
# counts open lines whose ordered quantity x price differs from their stated total beyond
# rounding (a price basis that is not per unit of quantity), so the figure says so instead of
# silently choosing. ``line_dates`` are the open lines' own expected dates (a BC line), so a
# header that differs from them is said.
_OPEN = "l.ordered_quantity > COALESCE(l.received_quantity, 0)"
_STATED = "l.line_total > 0 AND l.line_total_currency IS NOT NULL AND l.ordered_quantity > 0"
_TO_RECEIVE = "(l.ordered_quantity - COALESCE(l.received_quantity, 0))"
# a line the view does not trust (``amount_basis`` migrated_unverified) carries no unit price and
# no line total there: it is unvalued here like any unpriced line, counted in ``open_unpriced``
_LINE_VALUE = (f"CASE WHEN {_STATED} THEN l.line_total * {_TO_RECEIVE} / l.ordered_quantity "
               f"WHEN l.unit_price > 0 THEN {_TO_RECEIVE} * l.unit_price END")
_LINE_CURRENCY = f"CASE WHEN {_STATED} THEN l.line_total_currency ELSE l.unit_price_currency END"
OPEN_LINES = (
    f"(SELECT count(*) FILTER (WHERE {_OPEN}) AS open_lines, "
    f"count(*) FILTER (WHERE {_OPEN} AND v.value IS NULL) AS open_unpriced, "
    f"count(DISTINCT v.currency) FILTER (WHERE {_OPEN} AND v.value IS NOT NULL) AS open_currencies, "
    f"min(v.currency) FILTER (WHERE {_OPEN} AND v.value IS NOT NULL) AS open_currency, "
    f"round(sum(v.value) FILTER (WHERE {_OPEN} AND v.value IS NOT NULL), 2) AS open_value, "
    f"count(*) FILTER (WHERE {_OPEN} AND {_STATED} AND l.unit_price > 0 AND "
    "abs(l.ordered_quantity * l.unit_price - l.line_total) > greatest(0.01, 0.01 * l.line_total)) "
    "AS open_basis_differs "
    "FROM purchase_order_lines l CROSS JOIN LATERAL "
    f"(SELECT {_LINE_VALUE} AS value, {_LINE_CURRENCY} AS currency) v "
    "WHERE l.po_handle = p.handle) ol")
LIST_COLS = ("p.po_number, p.supplier_po_number, p.supplier, p.days_late, p.promised_date, p.requested_date, "
             "p.date_basis, p.header_requested_date, p.open_lines, p.open_unpriced, p.open_currencies, "
             "p.open_currency, p.open_value, p.open_basis_differs, "
             "p.total, p.total_currency, p.lines_total, p.lines_total_currency, "
             "p.purchaser, p.line_count, p.handle, p.withheld")


def _late_family(prefix: str, frm: str, base: str) -> dict[str, "Query"]:
    """The count, the list and the suppliers of the live late orders, and the count and list of
    the stale ones, over ``frm`` (aliased ``p``) restricted by ``base``; all drop the closed.
    Materializes the base join first so Postgres never pushes ``STALE``'s correlated
    ``record_links`` / ``records`` subplans across every row of ``purchase_orders`` before
    joining against ``alerts`` (1,455 ms -> ~5 ms on ``alerts_late_po_stale_count``)."""
    base_cols = (
        # the number staff and suppliers use, read through the row's JSON as the pilot
        # column is (a table built before the column reads none rather than failing)
        "p.po_number, (to_jsonb(p) ->> 'supplier_po_number') AS supplier_po_number, "
        "p.supplier, p.days_late, p.promised_date, "
        f"p.requested_date, p.order_date, p.total, p.total_currency, {_PO_FALLBACK_AMOUNT}, "
        # the columns a table built before them reads as none, never failing
        "to_jsonb(p) ->> 'date_basis' AS date_basis, "
        "(to_jsonb(p) ->> 'header_requested_date')::date AS header_requested_date, "
        "ol.open_lines, ol.open_unpriced, ol.open_currencies, ol.open_currency, ol.open_value, ol.open_basis_differs, "
        "p.purchaser, p.line_count, p.handle, p.withheld"
    )
    cte = (f"WITH base AS MATERIALIZED (SELECT {base_cols} FROM {frm} "
           f"LEFT JOIN LATERAL {OPEN_LINES} ON true WHERE {base} AND {CLOSED}) ")
    order = " ORDER BY p.days_late DESC NULLS LAST, p.po_number, p.handle "
    page = "LIMIT %(limit)s OFFSET %(offset)s"
    return {
        f"{prefix}_count": Query(
            f"{cte}SELECT count(DISTINCT p.handle) AS late FROM base p WHERE {STALE} IS NOT TRUE",
            ("closed", "alive")),
        f"{prefix}_list": Query(
            f"{cte}SELECT {LIST_COLS} FROM base p WHERE {STALE} IS NOT TRUE{order}{page}",
            ("closed", "alive", "limit", "offset"), MAX_ROWS),
        f"{prefix}_suppliers": Query(
            f"{cte}SELECT supplier, late, count(*) OVER () AS suppliers FROM (SELECT p.supplier, "
            f"count(DISTINCT p.handle) AS late FROM base p WHERE {STALE} IS NOT TRUE "
            "AND p.supplier IS NOT NULL GROUP BY p.supplier) s "
            "ORDER BY late DESC, supplier LIMIT %(limit)s",
            ("closed", "alive", "limit"), MAX_ROWS),
        # every late order by the date it is late against and whether it shows no sign of life:
        # the same base, closed and stale tests as the count and the lists, so the groups add up
        # to exactly the two lists' totals (one definition; nothing dropped)
        f"{prefix}_buckets": Query(
            f"{cte}SELECT s.date_basis, s.stale, count(DISTINCT s.handle) AS late FROM "
            f"(SELECT p.date_basis, p.handle, {STALE} IS TRUE AS stale FROM base p) s "
            "GROUP BY 1, 2 ORDER BY 1, 2", ("closed", "alive"), 20),
        f"{prefix}_stale_count": Query(
            f"{cte}SELECT count(DISTINCT p.handle) AS late FROM base p WHERE {STALE} IS TRUE",
            ("closed", "alive")),
        f"{prefix}_stale_list": Query(
            f"{cte}SELECT {LIST_COLS} FROM base p WHERE {STALE} IS TRUE{order}{page}",
            ("closed", "alive", "limit", "offset"), MAX_ROWS),
    }


# Each read is one statement over the guarded views; parameters bind as %(name)s.
QUERIES: dict[str, Query] = {
    # Home / My work / Watching: the late purchase orders (the PO view's own verdict)
    # the open purchase orders a reader may see, late first then newest (the warm-up reads their
    # pages ahead: a first open of an order nobody opened since a refresh was 12-24 s cold)
    "open_po_list": Query(
        "SELECT po_number, handle, withheld FROM purchase_orders WHERE "
        + where_sql("open_purchase_orders") + " ORDER BY " + where_sql("late_purchase_orders")
        + " DESC NULLS LAST, order_date DESC NULLS LAST, po_number, "
        "handle LIMIT %(limit)s", ("limit",), MAX_ROWS),
    # customer orders past their required date and still worked (the late_orders measure)
    "late_order_count": Query(
        "SELECT count(DISTINCT handle) AS late FROM sales_orders WHERE "
        + where_sql("late_orders") + " AND NOT " + LEGACY_ORDER),
    "late_order_list": Query(
        "SELECT order_number, customer, customer_po, days_late, required_date, order_date, "
        "value, value_currency, salesperson, handle, withheld FROM sales_orders "
        "WHERE " + where_sql("late_orders") + " AND NOT " + LEGACY_ORDER +
        " ORDER BY days_late DESC, order_number, handle LIMIT %(limit)s OFFSET %(offset)s",
        ("limit", "offset"), MAX_ROWS),
    # the SQL alert rules' open alerts (``operating.pg.alerts``; the guarded ``alerts`` view
    # shows one only when the reader holds every row it was computed from, as the door is
    # now). ``rules``: the alert types asked for, comma-separated (the page sends the ones on
    # and routed for the reader). Only a rule whose last finished run is within
    # ``alerts.STALE_MINUTES`` (``_FRESH``) is read: an older one's items are never shown
    # (the page says "unavailable since", from ``alert_runs``), in the same snapshot.
    "alerts_count": Query(
        "SELECT rule, count(*) AS open, min(since) AS oldest FROM alerts WHERE state = 'open' "
        "AND rule = ANY(string_to_array(%(rules)s, ',')) AND " + _FRESH + " AND " + _NOT_CLOSED
        + " GROUP BY rule ORDER BY rule", ("rules", "closed"), 64),
    # ``subject``: the alerted record's own name (its ``records`` row as this reader may see
    # it; none when they may not), so a row is titled "BE FIT NOW", never "Portal customer"
    "alerts_open": Query(
        "SELECT rule, kind, record_table, handle, topic, why, since, first_seen, "
        "(SELECT r.label FROM records r WHERE r.handle = alerts.handle ORDER BY r.record_id "
        "LIMIT 1) AS subject, "
        "COALESCE("
        "(SELECT p.days_late FROM purchase_orders p WHERE alerts.record_table = 'purchase_orders' "
        "AND p.handle = alerts.handle LIMIT 1), "
        "(SELECT s.days_late FROM sales_orders s WHERE alerts.record_table = 'sales_orders' "
        "AND s.handle = alerts.handle LIMIT 1)"
        ") AS days_late, "
        "(SELECT p.supplier FROM purchase_orders p WHERE alerts.record_table = 'purchase_orders' "
        "AND p.handle = alerts.handle LIMIT 1) AS supplier "
        "FROM alerts "
        "WHERE state = 'open' AND rule = ANY(string_to_array(%(rules)s, ',')) AND " + _FRESH +
        " AND " + _NOT_CLOSED + " ORDER BY since, rule, handle, topic LIMIT %(limit)s "
        "OFFSET %(offset)s", ("rules", "closed", "limit", "offset"), MAX_ROWS),
    # the alerts that state a money impact, biggest first (Home's Financials)
    "alerts_impact_top": _impact_top(),
    # Home's Pricing to review: the price alerts on recent sales, money at risk first
    "pricing_review": _pricing_review(),
    # per rule its last finished run and last run (no reason text)
    "alert_runs": Query("SELECT rule, ok_at, run_at, status FROM alert_runs ORDER BY rule",
                        (), 64),
    # Home's and the late list's late POs as the po_late alert rule found them: the alert
    # joined to the order's own row (both guarded views: a row only when the reader may see
    # the alert AND the order; its cells as the order view masks them)
    "views_as_of": Query("SELECT view, built_at FROM view_state ORDER BY view", (), 64),
    # ---- the one search box: every kind of business record by name or number --------
    # two parallel workers at most: measured on the live box at load ~42 (owner's door,
    # 11-22): one search 0 workers p95 453 ms, 2 -> 209, 4 -> 163; four at once 2 -> p95 320
    # ms, 4 -> 299 but max 685 ms (workers contend). Two keeps most of the gain at half the CPU.
    "find": Query(FIND_SQL, ("q", "limit"), 50, workers=2),
    "find_near": Query(FIND_NEAR_SQL, ("q", "limit"), 20),
    # ---- the account page: a customer (``handle``) or a chain (``chain``: every store
    # account under it, rolled up). The other parameter is '' (matches nothing).
    "customer_accounts": Query(
        "SELECT name, customer_code, codes, currency, salesperson, credit_limit, "
        "credit_limit_currency, blocked, chain, chain_code, chain_basis, email, phone, "
        "contact_person, handle, withheld FROM customers WHERE handle = NULLIF(%(handle)s, '') "
        "OR chain = NULLIF(%(chain)s, '') ORDER BY name, handle LIMIT 500",
        ("handle", "chain"), 500),
    "customer_chain_size": Query(
        "SELECT count(*) AS accounts FROM customers WHERE chain = (SELECT chain FROM "
        "customers WHERE handle = %(handle)s)", ("handle",)),
    "customer_open_orders": Query(
        "SELECT order_number, customer, customer_po, order_date, required_date, "
        "days_late, value, value_currency, salesperson, line_count, of_record, "
        "source_systems, handle, withheld FROM sales_orders "
        f"WHERE {where_sql('open_orders')} AND {_CUSTOMER} "
        "AND NOT (order_number IS NULL AND order_date IS NULL AND value IS NULL "
        "         AND customer_po IS NOT NULL AND EXISTS ("
        "           SELECT 1 FROM sales_orders s2 WHERE s2.status = 'open' "
        "           AND s2.customer_handle = sales_orders.customer_handle "
        "           AND s2.customer_po = sales_orders.customer_po AND s2.order_number IS NOT NULL)) "
        "ORDER BY required_date NULLS LAST, order_number NULLS LAST, handle LIMIT %(limit)s",
        ("handle", "chain", "limit"), MAX_ROWS),
    "customer_open_totals": Query(
        "SELECT value_currency AS currency, count(*) AS orders, sum(value) AS value, "
        "count(*) FILTER (WHERE value IS NULL) AS unvalued, "
        "count(*) FILTER (WHERE " + where_sql("late_orders") + ") AS late "
        "FROM sales_orders "
        f"WHERE {where_sql('open_orders')} AND {_CUSTOMER} "
        "AND NOT (order_number IS NULL AND order_date IS NULL AND value IS NULL "
        "         AND customer_po IS NOT NULL AND EXISTS ("
        "           SELECT 1 FROM sales_orders s2 WHERE s2.status = 'open' "
        "           AND s2.customer_handle = sales_orders.customer_handle "
        "           AND s2.customer_po = sales_orders.customer_po AND s2.order_number IS NOT NULL)) "
        "AND NOT (NOT COALESCE(of_record, true) AND source_systems = 'bc' "
        "         AND customer_po IS NOT NULL AND EXISTS ("
        "           SELECT 1 FROM sales_orders s3 WHERE s3.status = 'open' "
        "           AND s3.customer_handle = sales_orders.customer_handle "
        "           AND s3.customer_po = sales_orders.customer_po AND COALESCE(s3.of_record, false))) "
        "GROUP BY 1 ORDER BY 1 NULLS LAST",
        ("handle", "chain"), 64),
    # every order of the account as the catalogue counts orders booked (``orders_booked``:
    # quotes and FileMaker order-entry forms are no orders), and its open ones
    "customer_order_count": Query(
        "SELECT count(DISTINCT handle) AS orders, min(order_date) AS first_order, "
        "max(order_date) AS last_order FROM sales_orders "
        f"WHERE {where_sql('orders_booked')} AND {_CUSTOMER}", ("handle", "chain")),
    "customer_owed": Query(
        "SELECT amount_due_currency AS currency, aging_bucket, count(*) AS documents, "
        "sum(amount_due) AS amount, count(*) FILTER (WHERE amount_due IS NULL) AS hidden "
        f"FROM customer_balances WHERE {_CUSTOMER} GROUP BY 1, 2 ORDER BY 1 NULLS LAST, 2",
        ("handle", "chain"), 64),
    "customer_invoices": Query(
        "SELECT invoice_number, customer, invoice_date, due_date, order_number, "
        "COALESCE(order_handle, (SELECT so.handle FROM sales_orders so "
        "WHERE so.order_number = sales_invoices.order_number "
        "AND so.customer_handle = sales_invoices.customer_handle "
        "ORDER BY COALESCE(so.of_record, false) DESC, so.handle LIMIT 1)) AS order_handle, "
        "total, total_currency, remaining, remaining_currency, handle, withheld "
        "FROM sales_invoices "
        f"WHERE NOT {pilot_or_test_sql('sales_invoices')} AND {_CUSTOMER} ORDER BY invoice_date DESC NULLS LAST, invoice_number DESC, handle "
        "LIMIT %(limit)s",
        ("handle", "chain", "limit"), MAX_ROWS),
    "customer_sales_years": Query(
        "SELECT subtotal_currency AS currency, " + _years_sql("invoice_date", "subtotal")
        # the records the catalogue counts as invoices (``invoices_issued``: test and pilot out),
        # credit notes too: sales net of them, though a credit note is no invoice issued
        + f" FROM sales_invoices, d WHERE {exclusions_sql('invoices_issued')} AND {_CUSTOMER} "
        "AND invoice_date >= d.last_start GROUP BY 1 ORDER BY 1 NULLS LAST",
        ("handle", "chain", "as_of"), 64, with_day=True),
    # ---- the supplier's account page (``handle``)
    "supplier_account": Query(
        "SELECT name, supplier_code, codes, currency, status, blocked, supplier_type, "
        "incoterms, lead_time_days, email, phone, website, source_systems, handle, withheld "
        "FROM suppliers WHERE handle = %(handle)s", ("handle",)),
    # the open purchase orders as ``open_purchase_orders`` counts them: a BC pilot order is
    # left out of the list and the totals unless asked for (the measure's stated exclusion)
    "supplier_open_pos": Query(
        "SELECT po_number, supplier, order_date, requested_date, promised_date, verdict, "
        "days_late, total, total_currency, purchaser, line_count, "
        + bc_pilot_po_sql() + " AS pilot, handle, withheld "
        "FROM purchase_orders WHERE " + where_sql("open_purchase_orders")
        + " AND supplier_handle = %(handle)s "
        "ORDER BY requested_date NULLS LAST, po_number, handle LIMIT %(limit)s",
        ("handle", "limit"), MAX_ROWS),
    # other supplier accounts by the same name (a BC payment vendor "X (EFT)" beside the
    # purchasing vendor "X" the POs name): listed beside the account, never merged into it
    "supplier_same_name": Query(
        "WITH me AS (SELECT " + _NAME_KEY.format(col="name") + " AS k FROM suppliers "
        "WHERE handle = %(handle)s) SELECT s.name, s.supplier_code, s.blocked, s.currency, "
        "s.source_systems, s.handle, s.withheld, "
        "(SELECT count(*) FROM purchase_orders p WHERE " + _open_po_where("p")
        + " AND p.supplier_handle = s.handle) AS open_pos "
        "FROM suppliers s, me "
        "WHERE s.handle <> %(handle)s AND me.k <> '' AND "
        + _NAME_KEY.format(col="s.name") + " = me.k ORDER BY s.name, s.handle LIMIT 10",
        ("handle",), 10),
    # the open orders' totals and late count over the measures' own rows; the BC pilot
    # orders the measure leaves out are counted beside (``pilot``), never inside them
    "supplier_open_totals": Query(
        "SELECT total_currency AS currency, count(*) FILTER (WHERE " + where_sql("open_purchase_orders")
        + ") AS orders, sum(total) FILTER (WHERE " + where_sql("open_purchase_orders") + ") AS value, "
        "count(*) FILTER (WHERE total IS NULL AND " + where_sql("open_purchase_orders") + ") AS unvalued, "
        "count(*) FILTER (WHERE " + where_sql("late_purchase_orders") + ") AS late, "
        "count(*) FILTER (WHERE " + _bucket("open_purchase_orders", "bc_pilot") + ") AS pilot "
        "FROM purchase_orders WHERE supplier_handle = %(handle)s AND ("
        + where_sql("open_purchase_orders") + " OR " + _bucket("open_purchase_orders", "bc_pilot")
        + ") GROUP BY 1 ORDER BY 1 NULLS LAST", ("handle",), 64),
    # every purchase order of the account as ``purchase_orders_placed`` counts them, the BC
    # pilot orders it counts in flagged beside (``pilot``) and its drafts beside, so a page
    # never counts the few its links listed
    "supplier_po_count": Query(
        "SELECT count(DISTINCT handle) FILTER (WHERE " + where_sql("purchase_orders_placed")
        + ") AS placed, count(DISTINCT handle) FILTER (WHERE status = 'draft') AS drafts, "
        "count(DISTINCT handle) FILTER (WHERE "
        + _bucket("purchase_orders_placed", "bc_pilot") + ") AS pilot, count(DISTINCT handle) AS orders, "
        "max(order_date) AS last_order "
        "FROM purchase_orders WHERE supplier_handle = %(handle)s", ("handle",)),
    "supplier_owed": Query(
        "SELECT amount_due_currency AS currency, aging_bucket, count(*) AS documents, "
        "sum(amount_due) AS amount, count(*) FILTER (WHERE amount_due IS NULL) AS hidden "
        "FROM supplier_balances WHERE supplier_handle = %(handle)s GROUP BY 1, 2 "
        "ORDER BY 1 NULLS LAST, 2", ("handle",), 64),
    "supplier_invoices": Query(
        "SELECT document_number, document_type, document_date, due_date, po_number, "
        "original_amount, original_amount_currency, amount_due, amount_due_currency, paid, "
        "handle, withheld FROM supplier_invoices WHERE NOT " + pilot_or_test_sql("supplier_invoices") + " AND "
        "supplier_handle = %(handle)s ORDER BY document_date DESC NULLS LAST, "
        "document_number DESC, handle LIMIT %(limit)s", ("handle", "limit"), MAX_ROWS),
    "supplier_buys_years": Query(
        "SELECT total_currency AS currency, " + _years_sql(
            "order_date", "total", "total IS NULL AND NOT "
            "('total' = ANY(COALESCE(withheld, ARRAY[]::text[])))")
        + " FROM purchase_orders, d WHERE " + where_sql("purchases_ordered") + " AND "
        "supplier_handle = %(handle)s AND order_date >= d.last_start GROUP BY 1 "
        "ORDER BY 1 NULLS LAST", ("handle", "as_of"), 64, with_day=True),
    # ---- the order pages: header, then its lines
    # total_basis / lines_total read by name from the row (NULL from a table built before
    # them, until the views' next rebuild: the page then shows the stated total only)
    "purchase_order": Query(
        "SELECT po_number, to_jsonb(p) ->> 'supplier_po_number' AS supplier_po_number, "
        "supplier, vendor_number, order_date, requested_date, "
        "promised_date, status, status_reason, verdict, verdict_reason, days_late, total, "
        "total_currency, to_jsonb(p) ->> 'total_basis' AS total_basis, "
        "(to_jsonb(p) ->> 'lines_total')::numeric AS lines_total, "
        "to_jsonb(p) ->> 'lines_total_currency' AS lines_total_currency, "
        "(to_jsonb(p) ->> 'header_lines_differ')::boolean AS header_lines_differ, purchaser, "
        "line_count, supplier_handle, source_systems, copy_statuses, "
        + bc_pilot_po_sql("p") + " AS pilot, handle, withheld "
        "FROM purchase_orders p WHERE handle = %(handle)s", ("handle",)),
    "purchase_order_lines": Query(
        "SELECT item_code, description, ordered_quantity, received_quantity, "
        "invoiced_quantity, uom, unit_price, unit_price_currency, line_total, "
        "line_total_currency, to_jsonb(purchase_order_lines) ->> 'amount_basis' AS amount_basis, "
        "expected_date, handle, withheld FROM purchase_order_lines "
        "WHERE po_handle = %(handle)s ORDER BY item_code NULLS LAST, description, handle "
        "LIMIT %(limit)s", ("handle", "limit"), MAX_ROWS),
    # ---- the precomputed page of a record (``operating.pg.record_pages``, the served store's
    # ``record`` items): every item of the merged record's page in one indexed statement; a cell
    # the reader may not read comes back with ``payload`` NULL and ``payload`` in ``withheld``
    "record_page": Query(
        "SELECT section, seq, payload, payload::text AS payload_text, src_handle, "
        "source_systems, handle, withheld "
        "FROM page_items WHERE page_kind = 'record' AND page_key = %(record_id)s "
        "ORDER BY section, seq "
        "LIMIT %(limit)s", ("record_id", "limit"), 2000),
    # ---- one stored plan section of a record (``operating.pg.plan_sections``): the late
    # section's answer, served only to a reader who holds the classes of every record it cites
    "plan_section": Query(
        "SELECT section, payload::text AS payload_text, comm_handles, handle, built_at, "
        "src_stamp, \"current\" FROM plan_section_items WHERE record_id = %(record_id)s AND section = %(section)s "
        "LIMIT 2", ("record_id", "section"), 2),
    "sales_order": Query(
        "SELECT order_number, customer, customer_code, customer_po, order_date, "
        "required_date, status, status_reason, order_type, days_late, value, value_currency, "
        "salesperson, line_count, customer_chain, customer_handle, source_systems, "
        "to_jsonb(s) ->> 'open_state' AS open_state, handle, "
        "withheld FROM sales_orders s WHERE handle = %(handle)s", ("handle",)),
    "sales_order_lines": Query(
        "SELECT item_code, item_name, description, ordered_quantity, shipped_quantity, "
        "outstanding_quantity, uom, unit_price, unit_price_currency, line_amount, "
        "line_amount_currency, handle, withheld FROM sales_order_lines "
        "WHERE order_handle = %(handle)s "
        "AND NOT ("
        "  NULLIF(trim(coalesce(item_code, '')), '') IS NULL "
        "  AND NULLIF(trim(coalesce(item_name, '')), '') IS NULL "
        "  AND NULLIF(trim(coalesce(description, '')), '') IS NULL "
        "  AND coalesce(ordered_quantity, 0) = 0 "
        "  AND coalesce(line_amount, 0) = 0"
        ") ORDER BY item_code NULLS LAST, description, handle "
        "LIMIT %(limit)s", ("handle", "limit"), MAX_ROWS),
    # ---- the item's page (``handle``): its row, its stock from the stock view, its batches
    "product": Query(
        "SELECT name, item_code, item_type, category, uom, active, blocked, unit_cost, "
        "unit_cost_currency, unit_price, unit_price_currency, hint, current_formula_code, "
        "latest_formula_code, formula_versions, batches_made, last_made_date, last_batch_code, "
        "last_quality_status, ph_24h_min, ph_24h_max, viscosity_24h_min, viscosity_24h_max, "
        "spec_suppliers, received_lots, lots_on_hold, customers, orders, open_orders, "
        "last_order_date, supply_cost_per_kg, supply_cost_per_kg_currency, handle, withheld "
        "FROM products WHERE handle = %(handle)s", ("handle",)),
    # the item's formula: the lines of its approved version (else its latest), each with
    # the previous version's percentage (``formulation_ingredients``)
    "product_formula": Query(
        "SELECT i.formula_code, i.material, i.material_code, i.material_handle, i.percentage, "
        "i.phase, i.order_of_addition, i.previous_percentage, i.change, f.previous_formula_code, "
        "(SELECT sum(p.percentage) FROM formulation_ingredients p WHERE p.formulation_handle = "
        "f.previous_handle) AS previous_total, i.handle, i.withheld "
        "FROM formulation_ingredients i JOIN formulations f ON f.handle = i.formulation_handle "
        "WHERE f.product_handle = %(handle)s AND f.formula_code = (SELECT coalesce("
        "p.current_formula_code, p.latest_formula_code) FROM products p WHERE p.handle = "
        "%(handle)s) "
        "ORDER BY i.phase NULLS LAST, i.order_of_addition NULLS LAST, i.percentage DESC NULLS "
        "LAST, i.handle LIMIT %(limit)s", ("handle", "limit"), MAX_ROWS),
    # its made batches' 24 h QC readings, newest first (the batches view's product rule)
    "product_qc": Query(
        "SELECT batch_code, realized_date, quality_status, qc_ph_24h, qc_viscosity_24h, "
        "qc_specific_gravity_24h, qc_appearance_24h, handle, withheld FROM batches "
        "WHERE product_handle = %(handle)s AND realized_date IS NOT NULL "
        "ORDER BY realized_date DESC, batch_code, handle LIMIT %(limit)s",
        ("handle", "limit"), MAX_ROWS),
    # a raw material's specifications, per supplier (``raw_material_specs``)
    "product_specs": Query(
        "SELECT supplier, supplier_handle, appearance_spec, ph_spec, specific_gravity_spec, "
        "viscosity_spec, solids_spec, status, handle, withheld FROM raw_material_specs "
        "WHERE material_handle = %(handle)s ORDER BY supplier NULLS LAST, handle "
        "LIMIT %(limit)s", ("handle", "limit"), MAX_ROWS),
    "product_stock": Query(
        "SELECT s.on_hand, s.on_hand_unit, s.as_of, s.status, s.status_reason, s.stock_source, "
        "s.handle, s.withheld FROM stock s WHERE s.product_handle = %(handle)s", ("handle",)),
    "product_expired_lots": Query(_stock_reads.expired_in_lots_sql(), ("handle",), 8),
    # the same for the items of one list page (``handles``: their handles, one per line)
    "stock_expired_lots": Query(_stock_reads.expired_in_lots_by_handle_sql(), ("handles",), MAX_ROWS),
    # a batch makes the item when it states the item's code, or (a batch that states no code)
    # when its schedule names the item as the bulk it makes (``BatchSchedule.for_bulk_product``
    # then ``BatchSchedule.for_batch_record``), the item read by any copy of its code
    "product_batches": Query(
        "WITH p AS MATERIALIZED (SELECT item_code FROM products WHERE handle = %(handle)s), "
        "k AS MATERIALIZED (SELECT handle FROM products WHERE item_code = (SELECT item_code "
        "FROM p) AND item_code IS NOT NULL UNION SELECT %(handle)s), "
        "s AS MATERIALIZED (SELECT DISTINCT r.to_handle FROM record_links r JOIN record_links f "
        "ON f.from_handle = r.from_handle AND f.link_type = 'BatchSchedule.for_bulk_product' "
        "WHERE r.link_type = 'BatchSchedule.for_batch_record' AND f.to_handle IN "
        "(SELECT handle FROM k)) "
        "SELECT b.batch_code, b.lot_number, b.status, b.quality_status, b.scheduled_date, "
        "b.planned_quantity, b.produced_quantity, b.handle, b.withheld, "
        "count(*) OVER () AS batches FROM batches b WHERE "
        "(b.item_code = (SELECT item_code FROM p) AND b.item_code IS NOT NULL) OR "
        "(b.item_code IS NULL AND b.handle IN (SELECT to_handle FROM s)) "
        "ORDER BY b.scheduled_date DESC NULLS LAST, b.batch_code, "
        "b.handle LIMIT %(limit)s", ("handle", "limit"), MAX_ROWS),
    # ---- the supplier invoice's page (``handle``): one row of the supplier invoices view
    "supplier_invoice": Query(
        "SELECT supplier, supplier_code, supplier_handle, document_number, document_type, "
        "document_date, due_date, original_amount, original_amount_currency, amount_due, "
        "amount_due_currency, paid, po_number, description, vendor_group, payee_class, "
        + bc_pilot_sql("supplier_invoices") + " AS pilot, "
        "handle, withheld FROM supplier_invoices WHERE handle = %(handle)s", ("handle",)),
    # ---- the batch's page (``handle``)
    "batch": Query(
        "SELECT b.batch_code, b.lot_number, b.product, b.item_code, b.status, b.quality_status, "
        "b.on_hold, b.scheduled_date, b.realized_date, b.released_date, b.planned_quantity, "
        "b.produced_quantity, to_jsonb(b) ->> 'planned_quantity_unit' AS planned_quantity_unit, "
        "to_jsonb(b) ->> 'produced_quantity_unit' AS produced_quantity_unit, "
        "to_jsonb(b) ->> 'order_list' AS order_list, "
        "(SELECT p.uom FROM products p WHERE p.item_code = b.item_code AND b.item_code IS NOT NULL LIMIT 1) AS product_uom, "
        "(SELECT string_agg(DISTINCT s.order_number, ', ' ORDER BY s.order_number) "
        " FROM record_links l JOIN sales_orders s ON s.handle = l.to_handle "
        " WHERE l.from_handle = b.handle AND l.link_type = 'Batch.for_sales_order' "
        " AND s.order_number IS NOT NULL) AS linked_orders, "
        "(SELECT a.why FROM alerts a WHERE a.handle = b.handle "
        " AND a.rule IN ('lot_on_hold', 'batch_hold', 'quality_hold', 'qc_hold') "
        " ORDER BY (a.state = 'open') DESC, a.since DESC NULLS LAST LIMIT 1) AS hold_reason, "
        "b.production_line, b.po_number, b.qc_ph_24h, b.qc_viscosity_24h, b.qc_tpc_yeast, "
        "b.tested_by, b.checked_by, b.handle, b.withheld FROM batches b WHERE b.handle = %(handle)s",
        ("handle",)),
    # ---- fast door-scoped record-page enrichments (single transaction, ACL-enforced)
    "sales_invoice_by_number": Query(
        "SELECT invoice_number, customer, customer_code, invoice_date, due_date, order_number, "
        "customer_po, status, subtotal, subtotal_currency, tax, tax_currency, total, total_currency, "
        "remaining, remaining_currency, source_systems, handle, withheld FROM sales_invoices "
        "WHERE invoice_number = %(number)s ORDER BY " + bc_pilot_sql("sales_invoices") + ", handle LIMIT 2",
        ("number",), 2),
    "sales_invoice_lines_by_number": Query(
        "SELECT item_code, item_name, description, line_type, quantity, quantity_unit, "
        "unit_price, unit_price_currency, revenue, revenue_currency, handle, withheld "
        "FROM sales_invoice_lines WHERE invoice_number = %(number)s "
        "ORDER BY handle LIMIT %(limit)s",
        ("number", "limit"), MAX_ROWS),
    "receivable_by_number": Query(
        "SELECT document_number, document_type, document_date, due_date, paid_date, status, "
        "original_amount, original_amount_currency, amount_due, amount_due_currency, "
        "order_number, customer_po, handle, withheld FROM receivable_documents "
        "WHERE document_number = %(number)s ORDER BY (status = 'open') DESC, handle LIMIT 4",
        ("number",), 4),
    "po_lines_by_number": Query(
        "SELECT po_number, item_code, description, ordered_quantity, received_quantity, "
        "invoiced_quantity, uom, unit_price, unit_price_currency, line_total, "
        "line_total_currency, to_jsonb(purchase_order_lines) ->> 'amount_basis' AS amount_basis, "
        "expected_date, po_handle, source_systems, handle, withheld "
        "FROM purchase_order_lines WHERE po_number = %(number)s "
        "AND (%(po_handle)s = '' OR po_handle = %(po_handle)s) "
        "ORDER BY expected_date NULLS LAST, item_code NULLS LAST, handle LIMIT %(limit)s",
        ("number", "po_handle", "limit"), MAX_ROWS),
    "assembly_order_by_code": Query(
        "SELECT order_number, status, product, item_code, scheduled_date, realized_date, "
        "expected_quantity, ordered_pieces, ordered_boxes, sample_quantity, batch_code, "
        "created_by, product_handle, batch_handle, handle, withheld FROM assembly_orders "
        "WHERE order_number = %(code)s LIMIT 2",
        ("code",), 2),
    "batch_by_code": Query(
        "SELECT batch_code, lot_number, product, item_code, status, quality_status, on_hold, "
        "scheduled_date, realized_date, released_date, planned_quantity, produced_quantity, "
        "to_jsonb(b) ->> 'order_list' AS order_list, handle, withheld FROM batches b "
        "WHERE batch_code = %(code)s LIMIT 2",
        ("code",), 2),
    "lot_by_handle_or_number": Query(
        "SELECT lot_number, product, item_code, qc_status, on_hold, "
        + _record_lists.LOT_STATE_SQL + " AS status, status_reason, "
        "remaining_quantity, remaining_unit, expiry_date, "
        "received_date, receipt_number, lab_id, product_handle, receipt_handle, "
        "source_systems, handle, withheld FROM lots "
        "WHERE handle = NULLIF(%(handle)s, '') OR lot_number = NULLIF(%(lot_number)s, '') "
        "ORDER BY (handle = NULLIF(%(handle)s, '')) DESC, received_date DESC NULLS LAST, "
        "handle LIMIT 5",
        ("handle", "lot_number"), 5),
    "sales_orders_by_numbers": Query(
        "SELECT order_number, customer, customer_po, status, value, value_currency, "
        "order_date, required_date, of_record, source_systems, handle, withheld "
        "FROM sales_orders WHERE order_number = ANY(string_to_array(%(numbers)s, ',')) "
        "OR customer_po = ANY(string_to_array(%(numbers)s, ',')) "
        "ORDER BY COALESCE(of_record, false) DESC, (value IS NOT NULL) DESC, "
        "(status = 'open') DESC, order_number, handle LIMIT 20",
        ("numbers",), 20),
    "purchase_orders_by_numbers": Query(
        "SELECT po_number, supplier_po_number, supplier, status, total, total_currency, "
        "order_date, requested_date, promised_date, " + bc_pilot_po_sql() + " AS pilot, "
        "source_systems, handle, withheld "
        "FROM purchase_orders "
        "WHERE upper(po_number) = ANY(string_to_array(%(numbers)s, ',')) "
        "OR upper(supplier_po_number) = ANY(string_to_array(%(numbers)s, ',')) "
        "ORDER BY " + bc_pilot_po_sql() + ", (status = 'open') DESC, "
        "(total IS NOT NULL) DESC, po_number, handle LIMIT 20",
        ("numbers",), 20),
}
# Home / My work / Watching: the late purchase orders (the PO view's own verdict) ...
# one purchase order as this reader sees it: receipts linked to it and the mail and Teams posts
# naming it after ``since`` (an ISO time, '' for ever): a close's signs of life (``po_closing``)
QUERIES["po_signs"] = Query(
    "SELECT p.handle, (SELECT count(*) FROM record_links l WHERE l.link_type = 'Receipt.receives' "
    "AND l.to_handle = p.handle) AS receipts, (SELECT array_agg(r.record_id) FROM records r "
    "WHERE r.handle = p.handle) AS record_ids FROM purchase_orders p WHERE p.handle = %(handle)s",
    ("handle",), 1)
# the late orders that could be stale before mail and Teams are asked: their needed-by day and the
# records a message may name them by (``po_closing.alive``)
QUERIES["late_po_candidates"] = Query(
    "SELECT p.handle, p.requested_date, (SELECT array_agg(r.record_id) FROM records r WHERE "
    "r.handle = p.handle) AS record_ids FROM purchase_orders p WHERE ((" + where_sql("late_purchase_orders", alias="p")
    + ") OR EXISTS (SELECT 1 FROM alerts a WHERE a.rule = 'po_late' AND a.state = 'open' "
    "AND a.handle = p.handle)) AND " + CLOSED + " AND " + STALE_CORE
    + " AND p.handle > %(after)s ORDER BY p.handle LIMIT " + str(MAX_ROWS), ("closed", "after"), MAX_ROWS)
# (a page of MAX_ROWS handles after ``after``: ``po_closing.params`` reads on until a short page)
# what the late count can judge, beside it: the open purchase orders as open_purchase_orders
# counts them (BC pilot orders counted in, as the late list counts them; orders closed here
# left out, as the late list leaves them), how many of them nothing dates
# (no requested-by date, no supplier date in a confirmation or mail: never late, never on
# time), how many its mail says arrived with no receipt posted, and the orders no record
# settles as open or closed (a Sage order Sage shows open, copies that disagree)
QUERIES["po_dating"] = Query(
    "SELECT count(DISTINCT p.handle) FILTER (WHERE " + _open_po_where("p") + ") AS open, "
    "count(DISTINCT p.handle) FILTER (WHERE " + _open_po_where("p") + " AND p.verdict_reason = "
    "'no_requested_date') AS undated, count(DISTINCT p.handle) FILTER (WHERE "
    + _open_po_where("p") + " AND p.verdict_reason = 'delivered_no_receipt') AS delivered, "
    "count(DISTINCT p.handle) FILTER (WHERE " + _open_po_where("p") + " AND p.verdict_reason = "
    "'no_requested_date' AND (to_jsonb(p) ->> 'supplier_date_note') IS NOT NULL) AS ship_only, "
    "count(DISTINCT p.handle) FILTER (WHERE p.status = 'unknown') AS status_unknown "
    "FROM purchase_orders p WHERE " + CLOSED,
    ("closed",))
QUERIES.update(_late_family("late_po", "purchase_orders p",
                            "(" + where_sql("late_purchase_orders", alias="p") + ")"))
# what the late count leaves out by default, each stated exclusion of the measure counted over the
# open late orders it would otherwise count (``measures.left_out_sql``: the disjoint buckets), so
# the card and the list say what they left out; closed orders are in no group (as the lists)
QUERIES["late_po_left_out"] = Query(
    "SELECT " + ", ".join(
        f"count(DISTINCT p.handle) FILTER (WHERE {on_alias(cond, 'purchase_orders', 'p')}) "
        f"AS {param['id']}" for param, cond in left_out_sql("late_purchase_orders"))
    + " FROM purchase_orders p WHERE " + CLOSED, ("closed",))


def _po_late_view_newer() -> str:
    """When ``purchase_orders`` was rebuilt strictly after ``po_late`` last ran (e.g. a
    midnight ET rollover before the 15-min alerts timer runs), include newly-late orders
    directly from the reader's guarded ``purchase_orders`` view while ``po_late`` itself
    is still fresh, matching ``LATE_PO``'s grace and legacy-stale bounds."""
    from operating.pg.alerts import LATE_GRACE_DAYS, LEGACY_STALE_DAYS, STALE_MINUTES
    return (
        "(EXISTS (SELECT 1 FROM alert_runs r JOIN view_state v ON v.view = 'purchase_orders' "
        f"WHERE r.rule = 'po_late' AND r.ok_at > now() - interval '{int(STALE_MINUTES)} minutes' "
        "AND NULLIF(v.built_at, '')::timestamptz > r.ok_at) "
        f"AND p.days_late > {int(LATE_GRACE_DAYS)} "
        f"AND NOT (p.days_late > {int(LEGACY_STALE_DAYS)} "
        f"AND COALESCE(p.requested_date, p.order_date) < COALESCE(p.as_of, CURRENT_DATE) - {int(LEGACY_STALE_DAYS)}))"
    )


# ... and as the po_late alert rule found them: open po_late alerts joined to the order's
# guarded row, still late by the measure (a BC pilot order the rule found before the pilot
# column is left out at once), both guarded views: a row only when the reader may see the
# order and the po_late rule is fresh. When ``purchase_orders`` has already rebuilt past
# ``po_late``'s last run, include newly-late rows from ``purchase_orders`` right away so
# Home, Sidebar, and /late never lag behind ``biz.purchase_orders`` / measure tiles.
QUERIES.update(_late_family(
    "alerts_late_po", "purchase_orders p",
    "((EXISTS (SELECT 1 FROM alerts a WHERE a.rule = 'po_late' AND a.state = 'open' "
    "AND a.handle = p.handle AND " + _FRESH.replace("rule", "a.rule", 1) + ") "
    "OR " + _po_late_view_newer() + ") "
    "AND " + where_sql("late_purchase_orders", alias="p") + ")"))


class PageReadError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _wanted(arguments: Mapping[str, Any]) -> list[tuple[str, Query, dict[str, Any]]]:
    """The reads asked for, each known and with exactly its parameters (fail closed)."""
    reads = arguments.get("reads") if isinstance(arguments, Mapping) else None
    if not isinstance(arguments, Mapping) or set(arguments) - {"reads", "ids"} \
            or not isinstance(reads, list) or not reads or len(reads) > MAX_READS \
            or not isinstance(arguments.get("ids", False), bool):
        raise PageReadError("invalid_request", f"send {{\"reads\": [{{\"name\": ...}}], "
                            f"\"ids\": false}} (1 to {MAX_READS} reads)")
    out = []
    for read in reads:
        if not isinstance(read, Mapping) or set(read) - {"name", "params"}:
            raise PageReadError("invalid_request", "a read is {name, params}")
        q = QUERIES.get(read.get("name"))   # type: ignore[arg-type]
        if q is None:
            raise PageReadError("unknown_read", f"no page read named {read.get('name')!r}")
        params = read.get("params") or {}
        if not isinstance(params, Mapping) or set(params) != set(q.params):
            raise PageReadError("invalid_request", f"{read['name']} takes {list(q.params)}")
        for k, v in params.items():
            if k == "limit" and (not isinstance(v, int) or isinstance(v, bool)
                                 or not 1 <= v <= q.rows):
                raise PageReadError("invalid_request", f"limit is 1..{q.rows}")
            if k == "offset" and (not isinstance(v, int) or isinstance(v, bool)
                                  or not 0 <= v <= MAX_OFFSET):
                raise PageReadError("invalid_request", f"offset is 0..{MAX_OFFSET}")
            if k == "as_of" and not (isinstance(v, str) and _ISO_DAY.match(v)):
                raise PageReadError("invalid_request", "as_of is a day (YYYY-MM-DD)")
            if not isinstance(v, (str, int)) or isinstance(v, bool) \
                    or (isinstance(v, str) and len(v) > (MAX_HANDLES_TEXT if k == "handles" else 200)):
                raise PageReadError("invalid_request", f"{k} is a string or an integer")
        out.append((read["name"], q, dict(params)))
    return out


_POOLS: dict[str, Any] = {}
_POOLS_LOCK = threading.Lock()


def _read_only(conn: Any) -> None:
    # as the store connection: autocommit, each read its own explicit READ ONLY transaction
    conn.autocommit = True
    conn.read_only = True


def pool_for(dsn: str) -> Any:
    """The page pool of the store at ``dsn`` (made on first use, kept for the process)."""
    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            from operating.pg.pool import Pool
            size = os.environ.get("PLX_PAGE_POOL", "")
            pool = _POOLS[dsn] = Pool(
                dsn, max_size=int(size) if size.isdigit() and 0 < int(size) <= 32
                else PAGE_POOL, timeout=POOL_WAIT, configure=_read_only, connect_timeout=5,
                statement_timeout_ms=int(PAGE_SECONDS * 1000))
        return pool


def _seconds() -> float:
    from operating import call_limits
    left = call_limits.seconds_left()
    if left is not None and left <= 0.5:
        raise PageReadError("timeout", "no time is left in this call for the page's reads")
    return PAGE_SECONDS if left is None else max(0.5, min(PAGE_SECONDS, left - 0.5))


def _ids(pg: Any, handles: list[str]) -> dict[str, dict[str, str]]:
    """The record each handle (already shown to the reader) opens: its current version's
    object, one read (``object_versions_by_handle``)."""
    if not handles:
        return {}
    out: dict[str, dict[str, str]] = {}
    with pg.transaction():
        pg.execute("SET TRANSACTION READ ONLY")
        pg.execute(f"SET LOCAL statement_timeout = {int(PAGE_SECONDS * 1000)}")
        for handle, oid, otype in pg.execute(
                "SELECT v.l1_handle, o.object_id, o.object_type FROM ontology.object_versions v "
                "JOIN ontology.objects o ON o.object_id = v.object_id "
                "WHERE v.l1_handle = ANY(%s) AND v.superseded_at IS NULL "
                "ORDER BY v.l1_handle, (o.object_type = 'CustomerPurchaseOrder'), o.object_id",
                (handles,)).fetchall():
            out.setdefault(handle, {"object_id": oid, "object_type": otype})
    return out


_STANDBY_READ_DSN: Any = None
_STANDBY_MARK_FAILED: Any = None


def set_standby_router(read_dsn_fn: Any, mark_failed_fn: Any) -> None:
    """Register the upper-layer standby router (called by ``operator_api.standby_reads``)."""
    global _STANDBY_READ_DSN, _STANDBY_MARK_FAILED
    _STANDBY_READ_DSN = read_dsn_fn
    _STANDBY_MARK_FAILED = mark_failed_fn


def _standby_target(dsn: str, door: Any = None) -> str:
    """Lag-guarded standby DSN for read-only page queries when healthy and current, else ``dsn``."""
    fn = _STANDBY_READ_DSN
    if fn is None:
        return dsn
    decided = getattr(door, "decided", None)
    stamp = decided.get("stamp") if isinstance(decided, Mapping) else None
    min_stamp = stamp if isinstance(stamp, int) else None
    try:
        chosen = fn(dsn, min_door_stamp=min_stamp)
    except Exception:  # noqa: BLE001
        return dsn
    return chosen or dsn


def _mark_standby_failed(dsn: str) -> None:
    fn = _STANDBY_MARK_FAILED
    if fn is None:
        return
    try:
        fn(dsn)
    except Exception:  # noqa: BLE001
        pass


class PageReads:
    """The reads over ``base`` (the host's ``OntologyTools``) through ``plx.sql``'s door,
    on the page pool's own connections."""

    def __init__(self, base: Any) -> None:
        self.base = base
        self.decided = threading.local()   # the door ``decide_door`` made on this thread

    def _dsn(self) -> str:
        conn = getattr(getattr(self.base, "store", None), "conn", None)
        dsn = getattr(conn, "dsn", None)
        # never ``conn._pg``: opening the store's live connection takes its lock
        if getattr(conn, "postgres", False) is not True or not isinstance(dsn, str):
            raise PageReadError("not_served", "page reads read the Postgres store only")
        return dsn

    def _allowed_files(self, dsn: str, actor: Any) -> tuple[list[str], str]:
        """(the linked files this reader's item gate lets through, sorted; a status): the status
        is '' or ``gate_error`` (the gate failed on at least one file: those are not allowed, the
        page says the files kind failed, never "0 files") or ``index_error`` (the linked files
        could not be listed). Every failure is logged."""
        import logging
        from operating.pg import sql_views
        log = logging.getLogger("operating.page_reads")
        try:
            with pool_for(dsn).connection() as pg:
                with pg.transaction():
                    handles = [r[0] for r in pg.execute(
                        f"SELECT DISTINCT comm_handle FROM {sql_views.person_schema()}.record_comms "
                        "WHERE comm_view = 'sharepoint_files'").fetchall()]
        except Exception as exc:  # noqa: BLE001 - said to the reader as files `failed`, and logged
            log.warning("linked files not listed: %s", type(exc).__name__)
            return [], "index_error"
        ahead = getattr(self.base.item_gate, "prefetch", None)
        if handles and callable(ahead):
            try:
                ahead(actor, handles)
            except Exception as exc:  # noqa: BLE001 - a read ahead decides nothing: logged, and the
                # gate below decides each file itself (an error there is the typed gate_error)
                log.warning("item gate read-ahead failed: %s", type(exc).__name__)
        allowed, failed = [], 0
        for h in handles:
            got = self.base._item_decision(actor, h)
            if got is None:
                failed += 1
            elif got:
                allowed.append(h)
        if failed:
            log.warning("item gate failed on %d of %d linked files", failed, len(handles))
        return sorted(allowed), "gate_error" if failed else ""

    def _decide_door(self, actor: Any, *, records_only: bool = False) -> dict[str, Any]:
        """The reader's door as a page read decides it (``actor``: the gated actor the host
        passes, under the policy the host pinned for this call), checked in a read
        transaction at the current stamp; kept on this thread for ``grant_ahead``.
        ``records_only=True`` decides the identical record ``Door`` and stamp without
        running the slow comms/SharePoint file-gate scan (used by ``/api/source`` for
        structured ``api://`` / ``bc://`` records, which never read comms or files)."""
        from operating.ontology_tools_sql import SqlTool, ToolError, reader_door, scoped_read
        door = reader_door(self.base, actor)
        dsn = self._dsn()
        comms: dict[str, str] | None = None
        if not records_only:
            # the communications views' six settings (``SqlTool._comms_settings``), decided here with
            # the door and held with it: a GET never decides them (the owner's first decision reads the
            # Teams windows for a minute and more)
            from operating.pg import business_comms as bc
            tool = SqlTool(self.base)
            comms = tool._comms_settings(self.base._scope(actor, self.base.clock()), actor)
            # SharePoint files: a FULL reader's are listed by the door alone (as plx.sql does,
            # business_comms.FILES_FULL). Any other reader's go through the host's item gate (the real
            # rule, one definition: ``_item_allowed``) over every file the index links, decided HERE,
            # ahead, with the door: the allowed handles are the seventh setting and the page keeps
            # only those (``served.comms_sql``). No item gate on the host: files stay off, said.
            if tool._files_reader(actor):
                comms = {**comms, bc.FILES_SETTING: bc.FILES_FULL, FILES_OK: "[]", FILES_STATE: ""}
            elif getattr(self.base, "item_gate", None) is not None:
                allowed, state = self._allowed_files(dsn, actor)
                comms = {**comms, bc.FILES_SETTING: bc.FILES_SEARCH, FILES_OK: json.dumps(allowed),
                         FILES_STATE: state}
            else:
                comms = {**comms, bc.FILES_SETTING: "", FILES_OK: "[]", FILES_STATE: ""}
        stamp = door_stamp(dsn)   # read before: a stamp moved since makes the door re-decided
        import psycopg
        with pool_for(dsn).connection() as pg:
            try:
                scoped_read(pg, door, lambda pg: None, 0, person=True)   # no statement limit
            except (psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedTable):
                # Read-only eval roles (plx_eval) hold plx_sql_reader (biz_sql), not
                # plx_page_reader (biz_page): verify the identical reader door through biz_sql
                # (stricter: also enforces ai_ok).
                scoped_read(pg, door, lambda pg: None, 0, person=False)
            except ToolError as exc:
                # ``scoped_read`` translates InsufficientPrivilege -> not_readable and
                # UndefinedTable -> unknown_view.
                if exc.code not in ("not_readable", "unknown_view"):
                    raise
                scoped_read(pg, door, lambda pg: None, 0, person=False)
        self.decided.value = (door, dsn, stamp, comms)
        return {"door": "decided"}

    def call(self, arguments: Mapping[str, Any], actor: Any, *, door: Any = None,
             dsn: str | None = None) -> dict[str, Any]:
        """``door``/``dsn``: the reader's door decided ahead (``operator_api.doors``, by
        ``_decide_door``: the same ``reader_door`` this decides otherwise) with its store, read
        on the caller's thread; both None: the door decided here from the host's policy for
        ``actor``. One without the other is refused."""
        from operating import call_limits
        from operating.ontology_tools_sql import Busy, ToolError, reader_door, scoped_read
        import psycopg
        from operating.pg.pool import PoolTimeout
        try:
            if (door is None) != (dsn is None):
                raise PageReadError("invalid_request", "a door ahead comes with its store")
            if isinstance(arguments, Mapping) and "resolve" in arguments:
                return self._resolve(arguments, dsn)
            if isinstance(arguments, Mapping) and "items_gate" in arguments:
                return self._items_gate(arguments, actor)
            if isinstance(arguments, Mapping) and arguments.get("decide_door"):
                if door is not None:
                    raise PageReadError("invalid_request", "a door ahead is not decided again")
                return self._decide_door(actor, records_only=arguments.get("decide_door") == "records")
            wanted = _wanted(arguments)
            dsn = dsn if dsn is not None else self._dsn()
            seconds = _seconds()

            def work(pg: Any) -> dict[str, Any]:
                from operating.pg import row_reads
                got: dict[str, Any] = {}
                server = None   # the server's own parallel workers, read once if needed
                # whole-row reads resolved to their columns from this transaction's catalog
                rels = row_reads.needed(q.text() for _n, q, _p in wanted)
                catalog = row_reads.columns(pg, rels) if rels else {}
                for name, q, params in wanted:
                    if q.workers is not None or server is not None:
                        if server is None:
                            (server,) = pg.execute("SELECT current_setting("
                                                   "'max_parallel_workers_per_gather')").fetchone()
                        pg.execute("SELECT set_config('max_parallel_workers_per_gather', %s, "
                                   "true)", (server if q.workers is None else str(q.workers),))
                    cur = pg.execute(row_reads.resolve(q.text(), catalog), params)
                    cols = [d.name for d in cur.description or ()]
                    rows = cur.fetchmany(q.rows)
                    got[name] = {"columns": cols, "rows": [list(r) for r in rows]}
                return got

            def _run_on(target_dsn: str) -> dict[str, Any]:
                with pool_for(target_dsn).connection() as pg:
                    # a person's page: the person-only views (Freightcom kept; no model reads
                    # this tool's answers), the reader's door decided in the read's own
                    # transaction on this connection (never the store's own)
                    # a read that has a live path (the record page's items, a plan section's
                    # stored row) never waits on a refresh's lock (it holds one on a swapped table
                    # for minutes): past LOCK_MS the door answers "not ready" and the page reads
                    # the live path. Every other read has none and keeps the longer wait.
                    has_live_path = any(name in LIVE_FALLBACK for name, _, _ in wanted)
                    reads = scoped_read(pg, door if door is not None else reader_door(
                                            self.base, actor), work, _seconds(),
                                        person=True, raw=any(q.raw for _n, q, _p in wanted),
                                        **({"lock_ms": LOCK_MS} if has_live_path else {}))
                    out: dict[str, Any] = {"reads": reads}
                    if arguments.get("ids"):
                        handles = sorted({row[r["columns"].index("handle")]
                                          for r in reads.values() if "handle" in r["columns"]
                                          for row in r["rows"]} - {None})
                        out["ids"] = _ids(pg, handles)
                return out

            target = _standby_target(dsn, door)
            if target != dsn:
                try:
                    return _run_on(target)
                except (PoolTimeout, psycopg.Error):
                    _mark_standby_failed(target)
                except ToolError as exc:
                    if exc.code not in ("unavailable", "not_ready", "timeout"):
                        raise
                    _mark_standby_failed(target)
            # Retry transient view-swap / recovery-conflict Busy errors briefly (matching
            # SqlTool._scoped) while respecting request cancellation and remaining deadline.
            for delay in (0.15, 0.35, None):
                try:
                    return _run_on(dsn)
                except Busy:
                    if delay is None or call_limits.cancelled():
                        raise
                    left = call_limits.seconds_left()
                    if left is not None and left <= delay + 0.5:
                        raise
                    time.sleep(delay)
        except PageReadError as exc:
            return {"error": {"code": exc.code, "message": exc.message}}
        except ToolError as exc:
            return {"error": {"code": exc.code, "message": exc.message[:600]}}
        except PoolTimeout:
            return {"error": {"code": "busy", "message": "every page connection is in use"}}
        except psycopg.Error as exc:   # the store could not be reached or refused
            return {"error": {"code": "unavailable", "message": type(exc).__name__}}


    def _items_gate(self, arguments: Mapping[str, Any], actor: Any) -> dict[str, Any]:
        """``{"items_gate": [handles]}``: which of these captured items (a mail attachment, a
        SharePoint file) this reader may open, decided by the host's item gate one by one
        (``_item_decision``: the one door of plx.read, plx.open and the page's linked files),
        after one batched read-ahead. ``allowed``: the handles it allows, in the order sent;
        ``failed``: the ones the gate itself failed on (never counted as allowed or refused).
        At most ``ITEMS_GATE_MOST`` handles a call (the caller sends the rest in the next);
        any other argument, or a handle that is not text, is refused."""
        import logging
        handles = arguments.get("items_gate")
        if set(arguments) != {"items_gate"} or not isinstance(handles, list) \
                or len(handles) > ITEMS_GATE_MOST or not all(
                    isinstance(h, str) and 0 < len(h) <= 2000 for h in handles):
            raise PageReadError("invalid_request", "send {\"items_gate\": [up to "
                                f"{ITEMS_GATE_MOST} handles]}}")
        if self.base is None or getattr(self.base, "item_gate", None) is None:
            raise PageReadError("not_served", "this reader's host has no item gate")
        prefetch = getattr(self.base, "prefetch_items", None)
        if callable(prefetch):
            prefetch(actor, handles)
        allowed, failed = [], []
        for h in handles:
            got = self.base._item_decision(actor, h)
            if got is None:
                failed.append(h)
            elif got:
                allowed.append(h)
        if failed:
            logging.getLogger("operating.page_reads").warning(
                "item gate failed on %d of %d items", len(failed), len(handles))
        return {"allowed": allowed, "failed": failed}

    def _resolve(self, arguments: Mapping[str, Any], dsn: str | None = None
                 ) -> dict[str, Any]:
        """``{"resolve": {"view": v, "object_id": id}}``: the handle of ``v``'s row read
        from that record (``handle`` None when there is none); ``{"resolve": {"view": v,
        "handle": h}}``: the handle of ``v``'s row naming the record ``h`` names, at the data
        version it is now (``record_handles``: a saved link from before a reload). Read from
        the lineage the build keeps, outside the door: the handle is for the page's own read
        through the door next, which shows the row only when the reader may read it; never
        returned to a reader (a page that finds no row says "not found" either way)."""
        from operating.pg import business_views as bv
        from operating.record_handles import record_key_sql, same_record_sql
        ask = arguments.get("resolve")
        by = next(iter(set(ask) - {"view"}), None) if isinstance(ask, Mapping) else None
        if set(arguments) != {"resolve"} or not isinstance(ask, Mapping) \
                or len(ask) != 2 or by not in ("object_id", "handle") \
                or ask.get("view") not in RESOLVABLE \
                or not isinstance(ask.get(by), str) \
                or not 0 < len(ask[by]) <= (700 if by == "object_id" else 4096):
            raise PageReadError("invalid_request", "send {\"resolve\": {\"view\": one of "
                                f"{sorted(RESOLVABLE)}, \"object_id\" or \"handle\": ...}}}}")
        where = ("object_ids @> ARRAY[%s]::text[]" if by == "object_id" else
                 same_record_sql("handle", "(SELECT k FROM asked)"))
        primary = dsn or self._dsn()
        target = _standby_target(primary)
        def _query_lineage(conn_dsn: str) -> Any:
            with pool_for(conn_dsn).connection() as pg:
                with pg.transaction():
                    pg.execute("SET TRANSACTION READ ONLY")
                    pg.execute(f"SET LOCAL statement_timeout = {int(PAGE_SECONDS * 1000)}")
                    if by == "object_id":
                        return pg.execute(
                            f"SELECT handle FROM {bv.SCHEMA}.lineage WHERE view = %s AND "
                            f"{where} ORDER BY handle LIMIT 1",
                            (ask["view"], ask["object_id"])).fetchone()
                    rows = pg.execute(
                        f"WITH asked AS (SELECT {record_key_sql('%s::text')} AS k) "
                        f"SELECT handle FROM {bv.SCHEMA}.lineage WHERE view = %s AND "
                        f"{where} ORDER BY handle LIMIT 2",
                        (ask["handle"], ask["view"])).fetchall()
                    # the row as asked, else the one row of that record; two versions of
                    # one record in a view is no answer (never a guess between them)
                    got = [r[0] for r in rows]
                    return ((ask["handle"],) if ask["handle"] in got else
                            (got[0],) if len(got) == 1 else None)
        if target != primary:
            try:
                got = _query_lineage(target)
                return {"handle": got[0] if got else None}
            except Exception:  # noqa: BLE001 - fall back to primary seamlessly
                _mark_standby_failed(target)
        from operating import call_limits
        import psycopg
        for delay in (0.15, None):
            try:
                got = _query_lineage(primary)
                return {"handle": got[0] if got else None}
            except (psycopg.errors.LockNotAvailable, psycopg.errors.SerializationFailure):
                if delay is None or call_limits.cancelled():
                    raise
                time.sleep(delay)
        return {"handle": None}


# the record pages a record id can open (``PageReads._resolve``)
RESOLVABLE = frozenset({"purchase_orders", "sales_orders", "customers", "suppliers", "products",
                        "batches", "supplier_invoices"})


def register(table: dict[str, dict[str, Any]], base: Any) -> PageReads:
    reads = PageReads(base)
    if TOOL_NAME in table:
        raise ValueError(f"tool already registered: {TOOL_NAME}")
    table[TOOL_NAME] = {"name": TOOL_NAME, "handler": lambda arguments, actor: reads.call(
        arguments, actor), "reads": reads}
    return reads


def grant_ahead(view: Any) -> tuple[Any, str, int | None, dict[str, str]]:
    """A worker job (``operator_api.doors``): the door of ``view``'s reader decided now by the
    exact call a page read decides it in (``plx.page`` with ``decide_door``: the host's gated
    actor and pinned policy, then ``_decide`` in a read transaction at the current stamp, which
    keeps it for the request), with the store's dsn, the stamp it was decided at and the communications views' six settings. The
    ``PageReads`` is the host's own (``view.access.host.table``): the view's wrapped tool table
    holds the handler only."""
    table = getattr(getattr(getattr(view, "access", None), "host", None), "table", None) or {}
    reads = (table.get(TOOL_NAME) or {}).get("reads")
    if not isinstance(reads, PageReads):
        raise PageReadError("not_served", "this reader's host serves no page reads")
    reads.decided.value = None
    out = view._call(TOOL_NAME, {"decide_door": True})
    if isinstance(out, Mapping) and "error" in out:
        raise PageReadError(str(out["error"].get("code")), str(out["error"].get("message")))
    got = getattr(reads.decided, "value", None)
    if got is None:
        raise PageReadError("not_served", "the door was not decided")
    return got


def grant_records_ahead(view: Any) -> tuple[Any, str, int | None, Any]:
    """Fast variant of ``grant_ahead`` deciding ONLY the reader's record ``Door`` and stamp
    (identical ACLs, skipping the slow comms/SharePoint file-gate scan) for structured
    record reads like ``/api/source``."""
    table = getattr(getattr(getattr(view, "access", None), "host", None), "table", None) or {}
    reads = (table.get(TOOL_NAME) or {}).get("reads")
    if not isinstance(reads, PageReads):
        raise PageReadError("not_served", "this reader's host serves no page reads")
    reads.decided.value = None
    out = view._call(TOOL_NAME, {"decide_door": "records"})
    if isinstance(out, Mapping) and "error" in out:
        raise PageReadError(str(out["error"].get("code")), str(out["error"].get("message")))
    got = getattr(reads.decided, "value", None)
    if got is None:
        raise PageReadError("not_served", "the door was not decided")
    return got


def door_stamp(dsn: str) -> int | None:
    """The door's stamp now (one indexed read of the one-row ``door_state``)."""
    from operating.pg import business_views as bv, door
    with pool_for(dsn).connection() as pg:
        with pg.transaction():
            pg.execute("SET TRANSACTION READ ONLY")
            return door.stamp(pg, bv.SCHEMA)


# Records' lists: one set of reads per business view, from its own metadata
# (``operating.record_lists``), never written per view
QUERIES.update(_record_lists.queries())

__all__ = ["TOOL_NAME", "QUERIES", "Query", "PageReads", "PageReadError", "pool_for",
           "register"]
