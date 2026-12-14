"""The business key of each core record type, per system, and the number a page shows.

One definition, read by the record pages (the title and the number a document must cite),
the evidence rule (``operating.record_evidence``: is a number one order's, or several
counterparties'?) and the nightly record-quality check (``operating.record_quality``).

Measured on the live business views (12-02, standby, every row):

=================  ======================================  =========================================
type               key (system of record's own number)     what one number can be
=================  ======================================  =========================================
purchase order     ``supplier_po_number`` (FileMaker's      ``po_number`` repeats across suppliers:
                   PO5508, else Sage's PO10005508): 10,855  310 numbers are two suppliers' orders
                   distinct of 10,856, none shared by two   (the Portal's and BC's series overlap).
                   suppliers. It is the number supplier     ``po_number`` + its systems: unique.
                   mail quotes (PO#5508, 5508).
sales order        ``order_number`` (Sage OR..., BC SO...)  3 numbers are two customers' orders
sales invoice      ``invoice_number``                       unique (81,967 of 81,967)
supplier invoice   ``(supplier, document_number)``          a supplier's own numbering: 736 numbers
                                                            repeat across suppliers (scoped to it)
customer           ``customer_code`` per system             298 names are 838 accounts: each its own
                   (Sage NUMB11, BC/Portal share the code)  Sage code and party (none share a party);
                                                            a name is never the key
supplier           ``supplier_code`` (vendor number)        names repeat across accounts likewise
product            ``item_code`` per system                 3,722 codes are held by several system rows
batch              ``batch_code``                           unique but 1
lot                ``(lot_number, item_code)``              1,303 lot numbers repeat across items
=================  ======================================  =========================================

So a number is shown with what makes it one record: the counterparty (orders, invoices) or
the code (accounts), and the systems holding it. Two rows with one number and different
counterparties are two records, never one (``holders``). The crosswalk between systems is
the business views' own join (``biz.lineage``: the records each row was read from, settled
twins only; ``biz.party_members``: one customer or supplier across systems); this module
reads it, never re-derives it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence


@dataclass(frozen=True)
class Kind:
    """A core type as its business view states it."""
    view: str
    noun: str                        # how a page names it ("PO", "order", "customer")
    keys: tuple[str, ...]            # number columns, the one staff quote first
    counterparty: Optional[str]      # the column naming the other side (None: a party itself)
    counterparty_handle: Optional[str]
    dates: tuple[str, ...]           # the record's own days, its first day first
    total: Optional[str] = None      # the header amount its lines add up to (before tax)
    total_basis: Optional[str] = None   # says when the total was computed from the lines
    lines: Optional[tuple[str, str, str]] = None   # (lines view, its key to the row, amount)
    line_count: Optional[str] = None
    name: Optional[str] = None       # a party's or product's name column
    scope: tuple[str, ...] = ()      # columns a key is unique within (a lot within its item)
    open_status: tuple[str, ...] = ()   # status words under which the record is still open
    status: Optional[str] = "status"
    types: tuple[str, ...] = ()      # the record types a row of the view is read from
    # (header column, lines column): two stated amounts of one record (before tax) whose
    # difference is counted once for the whole view, never decided per record
    differs: Optional[tuple[str, str]] = None


KINDS: dict[str, Kind] = {
    "purchase_order": Kind(
        "purchase_orders", "PO", ("supplier_po_number", "po_number"), "supplier",
        "supplier_handle", ("order_date", "requested_date", "promised_date"), "subtotal",
        None, ("purchase_order_lines", "po_handle", "line_total"), "line_count",
        open_status=("open", "draft", "unknown"), types=("PurchaseOrder",),
        differs=("subtotal", "lines_total")),
    "sales_order": Kind(
        "sales_orders", "order", ("order_number",), "customer", "customer_handle",
        ("order_date", "required_date", "last_activity"), "value", "value_basis",
        ("sales_order_lines", "order_handle", "line_amount"), "line_count",
        open_status=("open", "unknown"), types=("SalesOrder",)),
    "sales_invoice": Kind(
        "sales_invoices", "invoice", ("invoice_number",), "customer", "customer_handle",
        ("invoice_date", "due_date"), "subtotal", None,
        ("sales_invoice_lines", "invoice_handle", "revenue"), types=("SalesInvoice",)),
    "supplier_invoice": Kind(
        "supplier_invoices", "supplier invoice", ("document_number",), "supplier",
        "supplier_handle", ("document_date", "due_date"), "original_amount", status=None,
        scope=("supplier_handle",), types=("SupplierInvoice",)),
    "customer": Kind("customers", "customer", ("customer_code",), None, None, (),
                     name="name", status="blocked", types=("Customer",)),
    "supplier": Kind("suppliers", "supplier", ("supplier_code",), None, None, (),
                     name="name", types=("Supplier", "Vendor")),
    "product": Kind("products", "item", ("item_code",), None, None, (), name="name",
                    status="active", types=("Product", "Item")),
    "batch": Kind("batches", "batch", ("batch_code", "lot_number"), None, None,
                  ("scheduled_date", "realized_date", "released_date"), name="product",
                  types=("Batch", "BatchSchedule")),
    "lot": Kind("lots", "lot", ("lot_number",), None, None, ("received_date", "expiry_date"),
                name="product", scope=("item_code",), status="qc_status", types=("Lot",)),
}

SYSTEM_WORDS = {"bc": "BC", "portal": "Portal", "filemaker": "FileMaker", "sage": "Sage",
                "fm": "FileMaker"}


def kind_of(object_id: str) -> Optional[str]:
    """The core kind a record of this object id's type is a row of (None: not a core type)."""
    otype = str(object_id).split(":", 1)[0]
    return next((k for k, spec in KINDS.items() if otype in spec.types), None)


def systems_said(source_systems: Any) -> str:
    """``"bc,filemaker,portal"`` as people say it: ``BC, FileMaker, Portal``."""
    parts = [p.strip() for p in str(source_systems or "").split(",") if p.strip()]
    return ", ".join(SYSTEM_WORDS.get(p, p) for p in parts)


def number(kind: str, row: Mapping[str, Any]) -> Optional[str]:
    """The number staff quote for the row: its first key column that holds one."""
    for col in KINDS[kind].keys:
        value = row.get(col)
        if value not in (None, ""):
            return str(value).strip()
    return None


# The record properties each key column of a kind is read from, in order (the business view
# reads them so: ``business_views_supply._po_row``): what one record's own cells name it by,
# for a page over that one record (``record_number``). A Portal PO migrated from FileMaker
# holds the Portal's own series number (PO100380, which BC's series reuses for another
# supplier's order) beside FileMaker's (PO5447, the number its supplier quotes).
RECORD_KEYS: dict[str, dict[str, tuple[str, ...]]] = {
    "purchase_order": {"supplier_po_number": ("fm_po_number", "sage_po_number"),
                       "po_number": ("po_number", "sage_po_number", "fm_po_number")},
}


def record_number(object_type: str, props: Mapping[str, Any]) -> Optional[str]:
    """The number staff quote for one record, by its own properties (``props``: property ->
    value): the kind's key columns in their order (``KINDS``), each read from the record
    properties ``RECORD_KEYS`` names. None: not a kind with record keys, or no number held."""
    kind = kind_of(f"{object_type}:")
    keys = RECORD_KEYS.get(kind or "")
    if keys is None:
        return None
    for col in KINDS[kind].keys:
        for prop in keys.get(col, ()):
            value = props.get(prop)
            if value not in (None, "") and str(value).strip():
                return str(value).strip()
    return None


def _norm_code(value: str, noun: str = "") -> str:
    """Case-insensitive canonical token for comparing a record's primary code against aliases."""
    s = " ".join(value.strip().upper().split())
    if not s:
        return ""
    compact = s.replace(" ", "").replace("-", "").replace("#", "")
    prefix = noun.strip().upper()
    if prefix:
        if s.startswith(prefix):
            tail = s[len(prefix):]
            if tail and (tail[0] in " -#:." or tail[0].isdigit()):
                rest = tail.lstrip(" -#:.").replace(" ", "").replace("-", "")
                if rest:
                    return f"{prefix}:{rest}"
        return f"{prefix}:{compact}"
    return compact


def display(kind: str, row: Mapping[str, Any]) -> dict[str, Optional[str]]:
    """What identifies the row to a person: ``number`` (the one staff quote), ``also`` (the
    other copies' numbers, each with nothing else), ``counterparty`` and ``systems``. A
    page title is ``number`` then ``counterparty``: two rows sharing a number are told
    apart by it, never merged."""
    spec = KINDS[kind]
    shown = number(kind, row)
    seen: set[str] = set()
    if shown:
        seen.add(shown.strip().upper())
        seen.add(_norm_code(shown, spec.noun))
    also = []
    for col in spec.keys:
        value = row.get(col)
        if value in (None, ""):
            continue
        for part in str(value).split(","):
            text = part.strip()
            if not text:
                continue
            upper = text.upper()
            norm = _norm_code(text, spec.noun)
            if upper in seen or (norm and norm in seen):
                continue
            seen.add(upper)
            if norm:
                seen.add(norm)
            also.append(text)
    cp = row.get(spec.counterparty) if spec.counterparty else row.get(spec.name or "")
    return {"number": shown, "also": ", ".join(also) or None,
            "counterparty": str(cp).strip() if cp not in (None, "") else None,
            "systems": systems_said(row.get("source_systems")) or None}


def label(kind: str, row: Mapping[str, Any]) -> str:
    """``PO5508 · Actera Ingredients (FileMaker, Portal; also PO100439)``."""
    d = display(kind, row)
    head = " · ".join(x for x in (d["number"], d["counterparty"]) if x)
    tail = "; ".join(x for x in (d["systems"], f"also {d['also']}" if d["also"] else None) if x)
    return f"{head} ({tail})" if tail else head


def holders(pg: Any, kind: str, value: str) -> list[dict[str, Any]]:
    """Every row of the kind's view holding ``value`` in any key column: (handle,
    counterparty handle or name, systems). More than one counterparty: the number is
    several records', and a document citing it alone is about none of them for sure."""
    spec = KINDS[kind]
    cp = spec.counterparty_handle or spec.counterparty or spec.name or "NULL"
    scope = ", ".join(spec.scope) if spec.scope else "NULL"
    where = " OR ".join(f"{c} = %(v)s" for c in spec.keys)
    rows = pg.execute(
        f"SELECT handle, {cp}::text AS counterparty, ({scope})::text AS scope, "
        f"source_systems FROM biz.{spec.view} WHERE {where}", {"v": value}).fetchall()
    return [_row(r, ("handle", "counterparty", "scope", "source_systems")) for r in rows]


def shared(rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the rows ``holders`` read are more than one record: different counterparties
    (or, for a party or product, simply more than one row); for a kind whose number is unique
    only within a scope (a lot within its item, a supplier's invoice within that supplier),
    more than one row within one scope."""
    groups: dict[Any, set] = {}
    for r in rows:
        scoped = r.get("scope") is not None
        groups.setdefault(r.get("scope"), set()).add(
            r.get("handle") if scoped else (r.get("counterparty") or r.get("handle")))
    return any(len(v) > 1 for v in groups.values())


def _row(r: Any, cols: Sequence[str]) -> dict[str, Any]:
    return dict(r) if isinstance(r, Mapping) else dict(zip(cols, r))


def crosswalk(pg: Any) -> dict[str, Any]:
    """Measured now, per type: rows, distinct numbers per key column, the numbers held by
    more than one counterparty, and the rows per system mix (the crosswalk's coverage)."""
    out: dict[str, Any] = {}
    for kind, spec in KINDS.items():
        cp = spec.counterparty_handle or spec.counterparty
        scope = list(spec.scope)
        entry: dict[str, Any] = {"view": spec.view, "keys": {}}
        entry["rows"] = int(pg.execute(f"SELECT count(*) FROM biz.{spec.view}").fetchone()[0])
        for col in spec.keys:
            group = ", ".join([col, *scope])
            many = (f"count(DISTINCT coalesce({cp}::text, '')) > 1" if cp
                    else "count(*) > 1")
            distinct, filled, multi = pg.execute(
                f"SELECT (SELECT count(DISTINCT ({group})) FROM biz.{spec.view} "
                f"WHERE {col} IS NOT NULL), (SELECT count(*) FROM biz.{spec.view} "
                f"WHERE {col} IS NOT NULL), (SELECT count(*) FROM (SELECT 1 FROM "
                f"biz.{spec.view} WHERE {col} IS NOT NULL GROUP BY {group} HAVING {many}) x)"
            ).fetchone()
            entry["keys"][col] = {"filled": int(filled), "distinct": int(distinct),
                                  "several_records": int(multi)}
        entry["systems"] = {str(s or ""): int(n) for s, n in pg.execute(
            f"SELECT source_systems, count(*) FROM biz.{spec.view} GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()}
        out[kind] = entry
    return out
