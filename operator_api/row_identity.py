"""How a row an answer read without its record's handle (``record://<view>/<number>``) is
named and found: by its view, its number and the party it names, never a bare number (BC,
FileMaker, the Portal and Sage reuse numbers), and badged with the found record's own
system. One definition for the evidence list (``ask_evidence``), the source page
(``backend_screens``) and the query records (``ask_queries``)."""
from __future__ import annotations

import logging
import re
from typing import Any, Optional, Sequence
from urllib.parse import quote, unquote

from .serving import open_url as source_open_url

LOG = logging.getLogger("operator_api.ask_evidence")
_IDENT = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


# The columns a view names a row's party in (``row_finder``: a number is looked for with it).
PARTY_COLUMNS = ("supplier", "customer")
# The columns a row read without its handle is named by (its record's number or code), in
# the order they are tried: one definition for the evidence list and the source page.
NUMBER_COLUMNS = ("po_number", "so_number", "order_number", "invoice_number", "quote_number",
                  "document_number", "batch_code", "batch_number", "customer_code", "vendor_code",
                  "supplier_code", "item_code", "sku", "number", "code")


# The kind of record a number column names, where that is not its view's own kind (a batch
# row's ``item_code`` is a product's): (record type, kind label, the views holding that kind).
# A row of a source system's own table (``sage.ar_ibh``: the Ask's raw reads since 12-10)
# reads no business view, so its number is looked for in its kind's views: without them
# every such row was a ``record://records/<number>`` source titled "Records" that never
# opened (12-10..16: 455 sources in 57 answers, e.g. a customer code from an AR read).
NUMBER_KINDS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "item_code": ("Product", "Product", ("products", "stock")),
    "sku": ("Product", "Product", ("products", "stock")),
    "po_number": ("PurchaseOrder", "Purchase order", ("purchase_orders", "purchase_order_lines")),
    "batch_code": ("Batch", "Production batch", ("batches", "production_batches")),
    "batch_number": ("Batch", "Production batch", ("batches", "production_batches")),
    "so_number": ("SalesOrder", "Sales order", ("sales_orders", "sales_order_lines")),
    "order_number": ("SalesOrder", "Sales order", ("sales_orders", "sales_order_lines")),
    "invoice_number": ("Invoice", "Invoice", ("sales_invoices", "purchase_invoices")),
    "document_number": ("Document", "Document", ("receivable_documents", "supplier_invoices")),
    "customer_code": ("Customer", "Customer", ("customers",)),
    "vendor_code": ("Supplier", "Supplier", ("suppliers",)),
    "supplier_code": ("Supplier", "Supplier", ("suppliers",)),
}


def row_handle(view: str, number: str, party: Optional[str] = None) -> str:
    """The handle of a row read without its record's handle: its view, its number and the party
    it names (``record://<view>/<number>?party=<party>``). A number alone is no identity: BC,
    FileMaker, the Portal and Sage reuse numbers (PO100109 is a Croda BC PO and a Charles
    Tennant Portal PO), so the record is found by number and party together (``row_record``)."""
    out = f"record://{view}/{quote(str(number), safe='')}"
    party = str(party or "").strip()
    return out + (f"?party={quote(party, safe='')}" if party else "")


def _row_parts(handle: str) -> Optional[tuple[str, str, Optional[str]]]:
    """(view, number, party) of a ``row_handle``; None for anything else."""
    if not isinstance(handle, str) or not handle.startswith("record://"):
        return None
    rest, _, query = handle[len("record://"):].partition("?")
    view, _, number = rest.partition("/")
    number = unquote(number)
    party = next((unquote(v) for k, _, v in (p.partition("=") for p in query.split("&"))
                  if k == "party" and v), None)
    if not view or not number or "/" in number:
        return None
    return view, number, party


def resolved_row_system(system: Optional[str], handle: str) -> str:
    """The system a row's record is held in, once found: its own handle's (a Sage ledger row a
    view names "BC" by default is Sage's; a Portal PO is the Portal's), else the row's."""
    from .ask_evidence import _VALID_SYSTEMS, _system_for_handle
    fallback = system if system in _VALID_SYSTEMS else "File"
    return _system_for_handle(handle, fallback=fallback)


def paired_handle(number_column: str, columns: Sequence[str]) -> Optional[str]:
    """The column holding the handle of the record a ``<x>_number`` or ``<x>_code`` column
    names, when the view has one (``<x>_handle``: ``order_number`` / ``order_handle`` on an
    order's lines, ``po_number`` / ``po_handle`` on a receipt's, ``customer_code`` /
    ``customer_handle`` on ``customer_balances``): the schema's own pairing, one rule for
    the evidence list and the source page."""
    for suffix in ("_number", "_code"):
        if number_column.endswith(suffix):
            stem = number_column[:-len(suffix)]
            pair = stem + "_handle"
            if pair in columns:
                return pair
            if stem == "vendor" and "supplier_handle" in columns:
                return "supplier_handle"
            if stem == "item" and "product_handle" in columns:
                return "product_handle"
            return None
    return None


def _one(find: Any, views: Sequence[str], columns: Sequence[str], number: str,
         party: Optional[str] = None) -> Optional[str]:
    """The one record ``number`` names across ``views`` (each ``column`` of each that has
    it, ``find``), of ``party`` when the row names one (``find(..., party=)``: never another
    party's record under the same number): None when none or several do."""
    found: set[str] = set()
    for view in dict.fromkeys(views):
        if not _IDENT.match(str(view)):
            continue
        for col in columns:
            if not _IDENT.match(str(col)):
                continue
            try:
                found_now = (find(str(view), str(col), str(number)) if not party
                             else find(str(view), str(col), str(number), party=str(party)))
                got = [h for h in (found_now or ()) if isinstance(h, str) and "://" in h]
            except Exception as error:  # noqa: BLE001 - said in the log; the row's snapshot stands
                LOG.warning("row record: %s.%s = %r not read (%s: %s)", view, col, number,
                            type(error).__name__, error)
                got = []
            found.update(got)
            if len(found) > 1:
                return None
    return next(iter(found)) if len(found) == 1 else None



def resolve_rows(items: list[dict[str, Any]], find: Any) -> int:
    """Give each row read without its handle (``record://<view>/<number>``) the handle of the
    record its number names (``find(view, column, number)``: the row's own record when one
    row holds that number, else the one record all of them are lines of), looked for in
    every view the row's statement read. That handle opens through ``/source`` (the reader's
    own gate decides it there); none or several leave the row's snapshot. Returns how many
    were resolved."""
    done = 0
    for it in items:
        view, col, num = it.get("_view"), it.get("_num_col"), it.get("_number")
        if not str(it.get("handle") or "").startswith("record://") or not (view and col and num):
            continue
        got = _one(find, [str(view), *[str(v) for v in it.get("_views") or ()]], [str(col)],
                   str(num), party=it.get("who"))
        if not got and it.get("_kind_views"):
            # the number's own kind (``NUMBER_KINDS``): the statement's views first, so a
            # view's own pairing is never outvoted by a second view
            got = _one(find, [str(v) for v in it["_kind_views"]], [str(col)], str(num),
                       party=it.get("who"))
        if got:
            it["handle"] = got
            it["open_url"] = source_open_url(got)
            it["system"] = resolved_row_system(it.get("system"), got)
            done += 1
    return done


def row_record(find: Any, handle: str) -> Optional[str]:
    """The record a ``row_handle`` names (``resolve_rows``' rule, its number looked for in
    each of the view's ``NUMBER_COLUMNS``, of the party the handle names when it names one);
    None without a database or when no single record is named."""
    parts = _row_parts(handle) if find is not None else None
    if parts is None:
        return None
    view, number, party = parts
    got = _one(find, [view], NUMBER_COLUMNS, number, party=party)
    if got is not None:
        return got
    # a row of a source table (``record://records/<number>``) or of a view that does not hold
    # the number: each number column's own kind, one record or none (``NUMBER_KINDS``)
    for column in NUMBER_COLUMNS:
        kind = NUMBER_KINDS.get(column)
        if kind and view not in kind[2]:
            got = _one(find, kind[2], [column], number, party=party)
            if got is not None:
                return got
    return None



def row_finder(backend: Any) -> Optional[Any]:
    """``find(view, column, number)``: the record ``biz.<view>``'s rows whose ``column`` is
    ``number`` name (``ask_evidence.resolve_rows``): for a ``<x>_number`` column the view
    pairs with a ``<x>_handle`` (the schema's own pairing: ``order_number`` / ``order_handle``
    on an order's lines, ``po_number`` / ``po_handle`` on a receipt's), the one record that
    column holds when every matching row holds the same (a line opens as its order, focused
    on the record the number is); else the row's own handle when one row holds the number;
    else the distinct handles (several: not one record). With ``party`` (the row's own
    supplier or customer) only that party's rows count, in any of the view's number columns:
    another party's record under the same number is never returned. Names are checked
    identifiers and the table must exist; every matching row is counted. None without a
    database."""
    from . import assist_routes

    pool = assist_routes._pool(backend)
    if pool is None:
        return None

    columns: dict[str, set[str]] = {}   # each view's columns, read once per finder

    def find(view: str, column: str, number: str, party: Optional[str] = None) -> list[str]:
        from psycopg import sql
        with pool.connection() as pg:
            pg.execute("SET LOCAL statement_timeout = '5s'")
            if view not in columns:
                columns[view] = {r[0] for r in pg.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                    "'biz' AND table_name = %s", (view,)).fetchall()}
            have = columns[view]
            if column not in have or "handle" not in have:
                pg.rollback()
                return []
            # the party the row names, where the view holds one: a number alone is no identity
            who = next((c for c in PARTY_COLUMNS if c in have), None) if party else None
            if who:
                # the number may be held in another of the view's number columns (a Portal
                # PO's own number beside the BC number the view calls po_number): with the
                # party fixed, each is the same record's
                cols = [column, *sorted(c for c in have if c.endswith("_number") and c != column)]
                where = sql.SQL("({}) AND lower(btrim({}::text)) = lower(btrim(%s))").format(
                    sql.SQL(" OR ").join(sql.SQL("{}::text = %s").format(sql.Identifier(c))
                                         for c in cols), sql.Identifier(who))
                args: tuple[Any, ...] = (*([number] * len(cols)), party)
            else:
                where = sql.SQL("{}::text = %s").format(sql.Identifier(column))
                args = (number,)
            pair = paired_handle(column, sorted(have))
            got = pg.execute(sql.SQL(
                "SELECT count(DISTINCT handle), min(handle), max(handle), "
                "count(DISTINCT {p}), min({p}), count(*) FILTER (WHERE {p} IS NULL) "
                "FROM {t} WHERE {w}").format(
                    p=sql.Identifier(pair) if pair else sql.SQL("NULL::text"),
                    t=sql.Identifier("biz", view), w=where),
                args).fetchone()
            pg.rollback()
        own, first, last, parents, parent, unlinked = got
        if not own:
            return []
        if pair and parents == 1 and not unlinked:
            return [str(parent)]   # the number is that record's, however many rows hold it
        if own == 1:
            return [str(first)]
        return [str(first), str(last)]

    return find
