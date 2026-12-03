"""General, ACL-enforced business-answer bundle tools for Ask (Wave 12B).

Each tool bundles a coherent operational read into ONE round-trip over the caller's own
guarded Postgres views (``<biz>_sql.<view>`` via ``operating.ontology_tools_sql.scoped_read``
as ``plx_sql_reader``, with DOOR v2, RLS, people exclusion, column markings, and Freightcom
filtering enforced identically to ``plx.sql``):

* ``plx.purchase_order_package``: PO header(s), lines, receipts & lots, supplier invoices,
  freight/customs/carrier bills, linked chain records, emails, Teams messages, attachments,
  and extracted mail delivery/ETA events.
* ``plx.party_relationship_brief``: customer/supplier snapshot (by name/code/handle, or
  ``overdue_customers=true`` / ``overdue_suppliers=true``) with open & overdue balances by
  currency, open orders, recent shipments, and last inbound/outbound email & Teams contact.
* ``plx.shipment_cost_package``: shipments, freight bills, carrier/broker/freight AP bills
  with per-currency totals, and linked shipping documents (BOL, POD, carrier/customs PDFs)
  joined to their parent emails via exact indexed handle equality.
* ``plx.pricing_catalog_brief``: product catalog + stock on hand, historical invoiced pricing
  for a customer (and optional benchmark customer), recent quotes, and price-list files.

Never weakens ACLs, never sums across currencies, and never hardcodes any customer, supplier,
item, or order.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from operating import open_refs
from operating.ontology_tools_identity import ToolError
from operating.pg import business_views as bv

PO_PACKAGE = "plx.purchase_order_package"
PARTY_BRIEF = "plx.party_relationship_brief"
SHIPMENT_COST = "plx.shipment_cost_package"
PRICING_BRIEF = "plx.pricing_catalog_brief"

TOOL_NAMES: tuple[str, ...] = (PO_PACKAGE, PARTY_BRIEF, SHIPMENT_COST, PRICING_BRIEF)

_CONTRACTS = json.loads(
    (Path(__file__).with_name("ontology_tool_contracts.json")).read_text(encoding="utf-8")
)["tools"]

TOOL_SPECS: tuple[dict[str, Any], ...] = tuple(
    {
        "name": name,
        "description": _CONTRACTS[name]["description"],
        "inputSchema": _CONTRACTS[name]["input"],
        "annotations": {"readOnlyHint": True},
    }
    for name in TOOL_NAMES
)

_DIGITS_RE = re.compile(r"\d+")
_SAFE_RE_ESCAPE = re.compile(r"([.^$*+?{}\[\]\\|()])")
_MAX_SNIPPET = 280
_MAX_TEXT_ARG = 200
_SHIPPING_DOC_PAT = (
    r"(bol|pod|freight|carrier|customs|broker|packing|commercial[ _-]?inv|"
    r"lading|waybill|manifest|shipment|delivery|sales by customer detail)"
)
_PRICING_DOC_PAT = r"(price|pricing|quote|catalog|rate|tariff|tier|sheet)"
_CHAIN_TYPES = (
    "FreightBill",
    "Shipment",
    "Container",
    "ContainerMember",
    "CustomsEntry",
    "SupplierConfirmation",
    "Receipt",
    "SupplierInvoice",
)


def _bad(message: str, hint: str | None = None) -> ToolError:
    return ToolError("invalid_request", message, hint)


def _plain(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, Decimal):
        return format(val, "f")
    if isinstance(val, (dt.date, dt.datetime)):
        return val.isoformat()
    if isinstance(val, (list, tuple)):
        return [_plain(v) for v in val]
    if isinstance(val, dict):
        return {k: _plain(v) for k, v in val.items()}
    return val


def _ref_of(handle: Any) -> str | None:
    if not isinstance(handle, str) or len(handle) < open_refs.MIN_CHARS or "://" not in handle:
        return None
    if handle.split("://", 1)[0] in open_refs.SCHEMES:
        return open_refs.short(handle)
    return None


def _with_ref(row: dict[str, Any], handle_key: str = "handle", ref_key: str = "ref") -> dict[str, Any]:
    ref = _ref_of(row.get(handle_key))
    if ref:
        row[ref_key] = ref
    return row


def _fetch_dicts(pg: Any, sql: str, params: Any = None, *, withheld_out: set[str] | None = None) -> list[dict[str, Any]]:
    cur = pg.execute(sql, params) if params is not None else pg.execute(sql)
    cols = [d[0] for d in cur.description or ()]
    out: list[dict[str, Any]] = []
    for raw in cur.fetchall():
        d = {cols[i]: _plain(raw[i]) for i in range(len(cols))}
        w = d.pop("withheld", None)
        if withheld_out is not None and isinstance(w, list):
            for col in w:
                if col:
                    withheld_out.add(str(col))
        out.append(d)
    return out


def _clean_str(args: Mapping[str, Any], key: str, *, max_len: int = _MAX_TEXT_ARG) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise _bad(f"{key} must be a string")
    text = val.strip()
    if not text:
        return None
    if len(text) > max_len:
        raise _bad(f"{key} is too long (max {max_len} characters)")
    return text


def _clean_date(args: Mapping[str, Any], key: str) -> str | None:
    text = _clean_str(args, key, max_len=20)
    if text is None:
        return None
    if bv.to_date(text) is None or len(text) < 10:
        raise _bad(f"{key} must be an ISO date YYYY-MM-DD")
    return text[:10]


def _clean_limit(args: Mapping[str, Any], default: int, maximum: int) -> int:
    val = args.get("limit")
    if val is None:
        return default
    if type(val) is not int or not 1 <= val <= maximum:
        raise _bad(f"limit must be an integer 1..{maximum}")
    return val


def _po_digits(text: str) -> str:
    found = _DIGITS_RE.findall(str(text or ""))
    return max(found, key=len) if found else ""


def _po_spellings(raw: str) -> list[str]:
    typed = raw.strip()
    if not typed:
        return []
    out = {typed, typed.upper()}
    d = _po_digits(typed)
    if d:
        out.add(d)
        out.add(f"PO{d}")
        out.add(f"PO-{d}")
        out.add(f"PO {d}")
        out.add(f"PO#{d}")
    return sorted(out)


def _word_bounded_digit_regex(tokens: Sequence[str]) -> str | None:
    """Word-bounded PostgreSQL regex matching exact PO numbers/digit runs without substring
    collisions (e.g. ``5482`` never matches ``548235`` or ``10005482``)."""
    parts = sorted({t for t in tokens if t and len(t) >= 3}, key=len, reverse=True)[:16]
    if not parts:
        return None
    escaped = "|".join(_SAFE_RE_ESCAPE.sub(r"\\\1", p) for p in parts)
    return rf"(^|[^0-9A-Za-z])(?:PO[#\-\s]*)?(?:{escaped})([^0-9]|$)"


def _annotate_invoice_payment(inv: dict[str, Any]) -> dict[str, Any]:
    """Attach an explicit plain-English ``payment_status`` field (``paid in full (0 due)``,
    ``open, <amt> <ccy> due``, or ``credit, <amt> <ccy>``) beside ``paid`` and ``amount_due``
    so callers never misread a paid AP invoice as unpaid or recommend holding it."""
    paid = inv.get("paid")
    raw_due = inv.get("amount_due")
    raw_orig = inv.get("original_amount")
    due_ccy = str(inv.get("amount_due_currency") or inv.get("original_amount_currency") or "").strip()
    due_date = str(inv.get("due_date") or "").strip()
    due_dec: Optional[Decimal] = None
    if raw_due not in (None, ""):
        try:
            due_dec = Decimal(str(raw_due))
        except Exception:  # noqa: BLE001
            due_dec = None
    orig_dec: Optional[Decimal] = None
    if raw_orig not in (None, ""):
        try:
            orig_dec = Decimal(str(raw_orig))
        except Exception:  # noqa: BLE001
            orig_dec = None
    if paid is True or (
        paid is not False
        and due_dec is not None and due_dec == Decimal("0")
        and orig_dec is not None and orig_dec > Decimal("0")
    ):
        inv["payment_status"] = "paid in full (0 due)"
    elif orig_dec is not None and orig_dec < Decimal("0") and due_dec is not None and due_dec == Decimal("0"):
        inv["payment_status"] = "credit applied (0 due)"
    elif due_dec is not None and due_dec > Decimal("0"):
        amt_str = f"{due_dec.quantize(Decimal('0.01')):,.2f}"
        ccy_part = f" {due_ccy}" if due_ccy else ""
        due_part = f", due {due_date}" if due_date else ""
        inv["payment_status"] = f"open, {amt_str}{ccy_part} due{due_part}"
    elif due_dec is not None and due_dec < Decimal("0"):
        amt_str = f"{due_dec.quantize(Decimal('0.01')):,.2f}"
        ccy_part = f" {due_ccy}" if due_ccy else ""
        inv["payment_status"] = f"credit, {amt_str}{ccy_part}"
    elif paid is False:
        inv["payment_status"] = "unpaid"
    else:
        inv["payment_status"] = "unknown"
    return inv


def _sum_by_currency(rows: Sequence[Mapping[str, Any]], amt_key: str, cur_key: str) -> dict[str, str]:
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for r in rows:
        raw = r.get(amt_key)
        if raw is None or raw == "":
            continue
        try:
            dec = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            continue
        cur = str(r.get(cur_key) or "UNKNOWN")
        totals[cur] += dec
    return {k: format(v.quantize(Decimal("0.01")), "f") for k, v in sorted(totals.items())}


def _extract_msg_ref(email_handle: str) -> str | None:
    """Extract Graph message_ref from ``graph-mail://<mailbox>/<msg_ref>@<change_key>``."""
    if not isinstance(email_handle, str) or not email_handle.startswith("graph-mail://"):
        return None
    rest = email_handle[len("graph-mail://"):]
    if "/" not in rest:
        return None
    msg = rest.split("/", 1)[1].split("@", 1)[0].split("#", 1)[0]
    return msg or None


def _enrich_attachments_with_emails(
    pg: Any,
    atts: list[dict[str, Any]],
    withheld: set[str],
    *,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    """Attach parent email date/sender/subject/handle to attachment rows using a single
    B-tree-indexed ``emails.handle = ANY(...)`` lookup (avoids non-leakproof ``split_part``
    joins over security-barrier views)."""
    if not atts:
        return []
    parent_by_att: dict[str, str] = {}
    for a in atts:
        h = str(a.get("handle") or "")
        if "#attachment=" in h:
            parent_by_att[h] = h.split("#attachment=", 1)[0]
    parent_handles = sorted(set(parent_by_att.values()))
    emails_by_h: dict[str, dict[str, Any]] = {}
    if parent_handles:
        em_rows = _fetch_dicts(
            pg,
            "SELECT handle, received_date, sender, subject, withheld "
            "FROM emails WHERE handle = ANY(%(eh)s)",
            {"eh": parent_handles},
            withheld_out=withheld,
        )
        emails_by_h = {r["handle"]: r for r in em_rows if r.get("handle")}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for a in atts:
        h = str(a.get("handle") or "")
        eh = parent_by_att.get(h)
        em = emails_by_h.get(eh or "")
        edate = em.get("received_date") if em else None
        if since and edate and str(edate) < since:
            continue
        if until and edate and str(edate) > until:
            continue
        dedupe = (str(a.get("name") or ""), str(edate or ""), str((em or {}).get("sender") or ""))
        if dedupe in seen:
            continue
        seen.add(dedupe)
        out.append({
            "name": a.get("name"),
            "extension": a.get("extension"),
            "size": a.get("size"),
            "handle": h,
            "email_date": edate,
            "email_sender": em.get("sender") if em else None,
            "email_subject": em.get("subject") if em else None,
            "email_handle": eh,
        })
    out.sort(key=lambda r: (str(r.get("email_date") or ""), str(r.get("name") or "")), reverse=True)
    return out


def _fetch_record_links_for_handles(
    pg: Any, handles: list[str], chain_types: Sequence[str], withheld: set[str],
    *, include_same_as: bool = True, limit: int = 200,
) -> list[dict[str, Any]]:
    """Fetch outgoing and incoming ``record_links`` in two separate indexed equality queries
    (``from_handle = ANY(...)`` and ``to_handle = ANY(...)`` — never an ``OR`` across two
    indexes on a security-barrier view)."""
    if not handles:
        return []
    cond = (
        "(link_type = 'PurchaseOrder.same_record_as' OR from_type = ANY(%(ct)s) OR to_type = ANY(%(ct)s))"
        if include_same_as
        else "(from_type = ANY(%(ct)s) OR to_type = ANY(%(ct)s))"
    )
    out = _fetch_dicts(
        pg,
        f"SELECT from_handle, to_handle, link_type, from_type, to_type, tier, withheld "
        f"FROM record_links WHERE from_handle = ANY(%(h)s) AND {cond} LIMIT %(lim)s",
        {"h": handles, "ct": list(chain_types), "lim": limit},
        withheld_out=withheld,
    )
    out += _fetch_dicts(
        pg,
        f"SELECT from_handle, to_handle, link_type, from_type, to_type, tier, withheld "
        f"FROM record_links WHERE to_handle = ANY(%(h)s) AND {cond} LIMIT %(lim)s",
        {"h": handles, "ct": list(chain_types), "lim": limit},
        withheld_out=withheld,
    )
    return out


def _internal_domains(pg: Any) -> list[str]:
    """Read internal company email domains dynamically from the reader's guarded ``staff``
    view (never hardcoded)."""
    rows = _fetch_dicts(
        pg,
        "SELECT DISTINCT lower(split_part(email, '@', 2)) AS dom "
        "FROM staff WHERE email LIKE '%@%'",
    )
    return sorted({str(r["dom"]).strip() for r in rows if r.get("dom")})


_PACKAGE_BUDGET_CHARS = 44_000
_ALWAYS_ENVELOPE_KEYS = frozenset({
    "subject", "email_subject", "sender", "email_sender", "author", "snippet", "name",
    "description", "supplier", "customer", "customer_chain", "chain", "quote", "chat_topic",
    "item_name", "path", "contact_person", "salesperson", "carrier", "shipper", "consignee",
    "email", "phone", "po_reference", "product", "party", "purchaser", "category",
    "receipt_note", "supplier_date_note", "status_reason", "verdict_reason",
    "required_date_note", "eta_means", "supplier_ref", "attachment", "attachments",
    "copy_statuses",
})


def _strip_nulls(value: Any, *, depth: int = 0) -> Any:
    """Drop ``None`` values inside nested row dicts (depth >= 1) so empty columns do not
    bloat JSON payloads while preserving top-level keys."""
    if isinstance(value, list):
        return [_strip_nulls(v, depth=depth + 1) for v in value]
    if isinstance(value, dict):
        if depth == 0:
            return {k: _strip_nulls(v, depth=1) for k, v in value.items()}
        return {k: _strip_nulls(v, depth=depth + 1) for k, v in value.items() if v is not None}
    return value


def _envelope_package(value: Any, tool_name: str) -> Any:
    """Wrap source-written strings in compact ``{"untrusted_text": ...}`` envelopes (same
    shape as ``plx.sql``) while keeping strictly typed fields (numbers, ISO dates, currencies,
    refs, handles, enums, codes) bare so MCP firewall output stays compact and safe."""
    from operating import injection_guard as ig
    from operating.mcp_server_catalog import CONTRACT_TYPING

    def walk(item: Any, key: str | None, path: str) -> Any:
        if ig.is_envelope(item):
            return item
        if isinstance(item, str):
            if key in _ALWAYS_ENVELOPE_KEYS:
                return {"untrusted_text": item[:ig.ENVELOPE_CHARS]}
            if key is not None and (
                ig._typed(key, item) or CONTRACT_TYPING.typed(key, item, path)
            ):
                return item
            if key in ("note", "contact_note", "overdue_basis", "truncation_note"):
                return item
            return {"untrusted_text": item[:ig.ENVELOPE_CHARS]}
        if isinstance(item, list):
            return [walk(v, key, path) for v in item]
        if isinstance(item, dict):
            return {
                k: walk(v, k, f"{path}.{k}" if path else k)
                for k, v in item.items()
            }
        return item

    return walk(value, None, "")


def _firewalled_len(payload: Mapping[str, Any], tool_name: str) -> int:
    from operating import mcp_server_results as msr
    fw = msr._firewall(payload, tool_name)
    return len(json.dumps(fw, ensure_ascii=False, separators=(",", ":")))


def _fit_budget(payload: dict[str, Any], tool_name: str, *, max_chars: int = _PACKAGE_BUDGET_CHARS) -> dict[str, Any]:
    """Ensure a package tool payload fits cleanly inside ``CLIENT_SHOWN_CHARS`` (48,000)
    even after MCP firewalling so live Ask calls never fail with ``result_too_large``."""
    if _firewalled_len(payload, tool_name) <= max_chars:
        return payload

    out = json.loads(json.dumps(payload, ensure_ascii=False))
    trimmed = False

    # Pass 1: drop verbose nested sub-lists inside customer/supplier party cards first
    for group_key in ("customers", "suppliers"):
        rows = out.get(group_key)
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict):
                continue
            bal = r.get("balances")
            if isinstance(bal, dict) and bal.get("top_overdue_invoices"):
                bal["top_overdue_invoices"] = []
                trimmed = True
            for ok_key in ("open_sales_orders", "open_purchase_orders"):
                od = r.get(ok_key)
                if isinstance(od, dict) and od.get("orders"):
                    od["orders"] = []
                    trimmed = True
            if r.get("recent_shipments"):
                r["recent_shipments"] = []
                trimmed = True
            lc = r.get("last_contact")
            if isinstance(lc, dict):
                for ch in ("last_inbound_email", "last_outbound_email", "last_teams_message"):
                    m = lc.get(ch)
                    if isinstance(m, dict):
                        m.pop("snippet", None)
                        m.pop("received_at", None)
                        m.pop("created_at", None)
    if trimmed and _firewalled_len(out, tool_name) <= max_chars:
        out["truncated"] = True
        out["truncation_note"] = (
            "Nested detail lists were compacted to fit the response size limit; "
            "query specific parties by name for full invoice and order lines."
        )
        return out

    # Pass 2: progressively halve list sections from secondary to primary until within budget
    list_paths: list[tuple[str, ...]] = [
        ("freight_and_customs", "linked_chain_records"),
        ("po_events",),
        ("teams_messages",),
        ("emails",),
        ("attachments",),
        ("receipt_lines",),
        ("shipping_documents",),
        ("carrier_emails",),
        ("related_purchase_orders",),
        ("price_files", "email_attachments"),
        ("price_files", "sharepoint_files"),
        ("quotes",),
        ("freight_and_customs", "carrier_broker_ap_invoices"),
        ("freight_and_customs", "freight_bills"),
        ("freight_ap_invoices",),
        ("freight_bills",),
        ("shipments",),
        ("supplier_invoices",),
        ("receipts",),
        ("lines",),
        ("products",),
        ("customer_pricing", "items"),
        ("reference_pricing", "items"),
        ("customers",),
        ("suppliers",),
        ("purchase_orders",),
    ]

    def _get_list(root: dict[str, Any], path: tuple[str, ...]) -> list[Any] | None:
        cur: Any = root
        for part in path:
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur if isinstance(cur, list) else None

    def _set_list(root: dict[str, Any], path: tuple[str, ...], val: list[Any]) -> None:
        cur: Any = root
        for part in path[:-1]:
            cur = cur[part]
        cur[path[-1]] = val

    for _round in range(16):
        if _firewalled_len(out, tool_name) <= max_chars:
            break
        changed = False
        for path in list_paths:
            lst = _get_list(out, path)
            if not lst:
                continue
            min_keep = 1 if path in (("purchase_orders",), ("customers",), ("suppliers",), ("products",)) else 0
            if len(lst) <= min_keep:
                continue
            # Try binary search when trimming a primary list so we keep the maximum rows that fit
            if path in (("customers",), ("suppliers",), ("products",), ("purchase_orders",)):
                lo, hi = min_keep, len(lst) - 1
                best = min_keep
                orig = list(lst)
                while lo <= hi:
                    mid = (lo + hi) // 2
                    _set_list(out, path, orig[:mid])
                    if _firewalled_len(out, tool_name) <= max_chars:
                        best = mid
                        lo = mid + 1
                    else:
                        hi = mid - 1
                _set_list(out, path, orig[:best])
            else:
                new_len = max(min_keep, len(lst) // 2)
                _set_list(out, path, lst[:new_len])
            changed = True
            trimmed = True
            if _firewalled_len(out, tool_name) <= max_chars:
                break
        if not changed:
            break

    if trimmed:
        if isinstance(out.get("counts"), dict):
            if isinstance(out.get("customers"), list) and "customers_returned" in out["counts"]:
                out["counts"]["customers_returned"] = len(out["customers"])
            if isinstance(out.get("suppliers"), list) and "suppliers_returned" in out["counts"]:
                out["counts"]["suppliers_returned"] = len(out["suppliers"])
        out["truncated"] = True
        out["truncation_note"] = (
            "Some rows were trimmed to fit the response size limit; "
            "pass a narrower filter or smaller limit to inspect remaining rows."
        )
    return out


def _finalize_package(payload: dict[str, Any], tool_name: str) -> dict[str, Any]:
    return _fit_budget(_envelope_package(_strip_nulls(_add_refs_deep(payload)), tool_name), tool_name)


def _add_refs_deep(value: Any, refs: dict[str, str] | None = None) -> Any:
    """Walk a returned package payload and attach short ``ref`` beside long handles while
    optionally collecting ``ref -> full_handle`` mappings."""
    if isinstance(value, list):
        return [_add_refs_deep(v, refs) for v in value]
    if isinstance(value, dict):
        out = {k: _add_refs_deep(v, refs) for k, v in value.items()}
        for hkey, rkey in (
            ("handle", "ref"),
            ("email_handle", "email_ref"),
            ("attachment_handle", "attachment_ref"),
            ("po_handle", "po_ref"),
            ("order_handle", "order_ref"),
        ):
            h = out.get(hkey)
            ref = _ref_of(h)
            if ref:
                out.setdefault(rkey, ref)
                if refs is not None:
                    refs[ref] = h
        return out
    return value


class PackageTools:
    """Serves the 4 general business-answer bundle tools strictly through ``SqlTool``'s
    reader-scoped guarded Postgres path."""

    def __init__(self, base: Any, sql_tool: Any | None = None) -> None:
        self.base = base
        self._sql_override = sql_tool

    @property
    def _sql(self) -> Any:
        if self._sql_override is None:
            from operating.ontology_tools_sql import SqlTool
            self._sql_override = SqlTool(self.base)
        return self._sql_override

    def call(self, name: str, arguments: Mapping[str, Any], actor: Any) -> dict[str, Any]:
        if name not in TOOL_NAMES:
            return {"error": {"code": "unknown_tool", "message": f"{name} is not a package tool"}}
        try:
            args = dict(arguments or {})
            unknown = sorted(set(args) - set(_CONTRACTS[name]["input"]["properties"]))
            if unknown:
                raise _bad(f"unknown arguments: {', '.join(unknown)}")
            if name == PO_PACKAGE:
                return self._purchase_order_package(args, actor)
            if name == PARTY_BRIEF:
                return self._party_relationship_brief(args, actor)
            if name == SHIPMENT_COST:
                return self._shipment_cost_package(args, actor)
            return self._pricing_catalog_brief(args, actor)
        except ToolError as exc:
            err: dict[str, Any] = {"code": exc.code, "message": exc.message[:600]}
            if exc.hint:
                err["hint"] = exc.hint[:600]
            return {"error": err}

    def _run_scoped(self, actor: Any, work: Any) -> Any:
        """Execute ``work(pg)`` inside ONE REPEATABLE READ READ ONLY transaction as
        ``plx_sql_reader`` over the caller's guarded ``<biz>_sql`` views, with DOOR v2, RLS,
        people exclusion, column markings, and comms reader settings enforced."""
        from operating.ontology_tools_sql import Door, reader_grant
        conn, scope = self._sql._reader(actor)
        door = Door(reader_grant(scope, full=self._sql._full(actor)))
        comms = self._sql._comms_settings(scope, actor)
        return self._sql._scoped(conn, door, work, extra=comms)

    # ------------------------------------------------------------------ 1. purchase_order_package

    def _purchase_order_package(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        po = _clean_str(args, "po", max_len=80)
        handle = _clean_str(args, "handle", max_len=512)
        supplier = _clean_str(args, "supplier", max_len=160)
        status = _clean_str(args, "status", max_len=20)
        include_pilot = bool(args.get("include_pilot", False))
        limit = _clean_limit(args, default=10, maximum=50)
        if not any((po, handle, supplier)):
            raise _bad("provide at least one of po, handle, or supplier")
        if status and status not in ("open", "closed", "draft", "unknown", "all"):
            raise _bad("status must be open, closed, draft, unknown, or all")

        def work(pg: Any) -> dict[str, Any]:
            withheld: set[str] = set()
            clauses: list[str] = []
            params: dict[str, Any] = {"lim": limit}
            if not include_pilot:
                clauses.append("pilot IS NOT TRUE")
            if handle:
                clauses.append("handle = %(handle)s")
                params["handle"] = handle
            if po:
                params["spellings"] = _po_spellings(po)
                clauses.append("(po_number = ANY(%(spellings)s) OR supplier_po_number = ANY(%(spellings)s))")
            if supplier:
                clauses.append("supplier ILIKE %(supplier)s")
                params["supplier"] = f"%{supplier}%"
            eff_status = status or ("all" if (po or handle) else "open")
            if eff_status != "all":
                clauses.append("status = %(status)s")
                params["status"] = eff_status
            where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
            pos = _fetch_dicts(
                pg,
                "SELECT po_number, supplier_po_number, supplier, vendor_number, order_date, "
                "requested_date, promised_date, status, status_reason, copy_statuses, "
                "receipt_note, supplier_date_note, verdict, verdict_reason, days_late, "
                "total, total_currency, total_basis, lines_total, lines_total_currency, "
                "purchaser, line_count, as_of, pilot, supplier_handle, source_systems, "
                f"handle, withheld FROM purchase_orders{where_sql} "
                "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(lim)s",
                params,
                withheld_out=withheld,
            )
            if not pos:
                pilot_matches: list[dict[str, Any]] = []
                if not include_pilot:
                    p_clauses = ["pilot IS TRUE"]
                    if handle:
                        p_clauses.append("handle = %(handle)s")
                    if po:
                        p_clauses.append("(po_number = ANY(%(spellings)s) OR supplier_po_number = ANY(%(spellings)s))")
                    if supplier:
                        p_clauses.append("supplier ILIKE %(supplier)s")
                    if eff_status != "all":
                        p_clauses.append("status = %(status)s")
                    try:
                        p_params = {**params, "pilot_lim": int(params["lim"]) + 1}
                        with pg.transaction():
                            pilot_matches = _fetch_dicts(
                                pg,
                                "SELECT po_number, supplier_po_number, supplier, order_date, "
                                "requested_date, status, verdict, days_late, total, total_currency, "
                                "source_systems, pilot, handle, withheld FROM purchase_orders "
                                f"WHERE {' AND '.join(p_clauses)} "
                                "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(pilot_lim)s",
                                p_params,
                                withheld_out=withheld,
                            )
                    except Exception:  # noqa: BLE001 - optional breakdown on stub DBs
                        pilot_matches = []
                pilot_truncated = len(pilot_matches) > int(params["lim"])
                if pilot_truncated:
                    pilot_matches = pilot_matches[:int(params["lim"])]
                return {
                    "ok": True,
                    "query": {k: v for k, v in (("po", po), ("handle", handle), ("supplier", supplier), ("status", eff_status)) if v},
                    "po_count": 0,
                    "purchase_orders": [],
                    **({"pilot_purchase_orders": pilot_matches,
                        "pilot_po_count": len(pilot_matches),
                        "pilot_truncated": pilot_truncated,
                        "pilot_totals_by_currency": _sum_by_currency(pilot_matches, "total", "total_currency")}
                       if pilot_matches else {}),
                    "note": (
                        f"No non-pilot POs matched, but {len(pilot_matches)} BC-only (pilot=true) PO(s) matched "
                        "(listed in pilot_purchase_orders; pass include_pilot=true for full lines/receipts/invoices)."
                        if pilot_matches
                        else "No purchase orders visible to you matched this query."
                        + (" (BC pilot rows were excluded; pass include_pilot=true to inspect pilot POs.)" if not include_pilot else "")
                    ),
                    "withheld_columns": sorted(withheld),
                    "partial": bool(withheld),
                }

            po_handles = [r["handle"] for r in pos if r.get("handle")]
            # Expand twin PO handles via PurchaseOrder.same_record_as (two indexed equality lookups)
            twin_rows = _fetch_record_links_for_handles(
                pg, po_handles, _CHAIN_TYPES, withheld, include_same_as=True, limit=200,
            )
            all_po_handles = set(po_handles)
            linked_chain: list[dict[str, Any]] = []
            seen_chain: set[str] = set()
            for lr in twin_rows:
                if lr.get("link_type") == "PurchaseOrder.same_record_as":
                    if lr.get("from_handle"):
                        all_po_handles.add(lr["from_handle"])
                    if lr.get("to_handle"):
                        all_po_handles.add(lr["to_handle"])
                else:
                    other_h = lr["to_handle"] if lr.get("from_handle") in all_po_handles else lr["from_handle"]
                    other_t = lr["to_type"] if lr.get("from_handle") in all_po_handles else lr["from_type"]
                    if other_h and other_h not in all_po_handles and other_h not in seen_chain:
                        seen_chain.add(other_h)
                        linked_chain.append({
                            "type": other_t,
                            "link_type": lr.get("link_type"),
                            "tier": lr.get("tier"),
                            "handle": other_h,
                        })
            all_handles_list = sorted(all_po_handles)
            # Also follow links from twin handles if any new twins were discovered
            extra_twins = sorted(all_po_handles - set(po_handles))
            if extra_twins:
                more_links = _fetch_record_links_for_handles(
                    pg, extra_twins, _CHAIN_TYPES, withheld, include_same_as=False, limit=150,
                )
                for lr in more_links:
                    other_h = lr["to_handle"] if lr.get("from_handle") in all_po_handles else lr["from_handle"]
                    other_t = lr["to_type"] if lr.get("from_handle") in all_po_handles else lr["from_type"]
                    if other_h and other_h not in all_po_handles and other_h not in seen_chain:
                        seen_chain.add(other_h)
                        linked_chain.append({
                            "type": other_t,
                            "link_type": lr.get("link_type"),
                            "tier": lr.get("tier"),
                            "handle": other_h,
                        })

            exact_nums = sorted({
                s
                for r in pos
                for raw in (r.get("po_number"), r.get("supplier_po_number"))
                if raw
                for s in _po_spellings(str(raw))
            })
            digit_tokens = sorted({
                d
                for r in pos
                for raw in (r.get("po_number"), r.get("supplier_po_number"))
                if raw and (d := _po_digits(str(raw)))
            })
            word_re = _word_bounded_digit_regex(digit_tokens)

            # 1. PO lines
            lines = _fetch_dicts(
                pg,
                "SELECT po_number, supplier, item_code, description, ordered_quantity, "
                "received_quantity, invoiced_quantity, uom, unit_price, unit_price_currency, "
                "line_total, line_total_currency, expected_date, po_handle, handle, withheld "
                "FROM purchase_order_lines "
                "WHERE (po_handle = ANY(%(h)s) OR po_number = ANY(%(n)s))"
                + (" AND pilot IS NOT TRUE" if not include_pilot else "")
                + " ORDER BY po_number, item_code LIMIT 200",
                {"h": all_handles_list, "n": exact_nums},
                withheld_out=withheld,
            )

            # 2. Receipts & receipt lines (lots)
            receipts = _fetch_dicts(
                pg,
                "SELECT receipt_number, received_date, status, po_number, supplier, "
                "line_count, total_received_qty, po_handle, handle, withheld "
                "FROM receipts "
                "WHERE (po_handle = ANY(%(h)s) OR po_number = ANY(%(n)s))"
                + (" AND pilot IS NOT TRUE" if not include_pilot else "")
                + " ORDER BY received_date DESC NULLS LAST LIMIT 100",
                {"h": all_handles_list, "n": exact_nums},
                withheld_out=withheld,
            )
            receipt_handles = [r["handle"] for r in receipts if r.get("handle")]
            receipt_lines = _fetch_dicts(
                pg,
                "SELECT receipt_number, received_date, po_number, product, item_code, "
                "received_quantity, unit, unit_cost, unit_cost_currency, lot_number, "
                "lab_id, expiry_date, receipt_handle, lot_handle, handle, withheld "
                "FROM receipt_lines "
                "WHERE (po_handle = ANY(%(h)s) OR po_number = ANY(%(n)s)"
                + (" OR receipt_handle = ANY(%(rh)s)" if receipt_handles else "")
                + ")"
                + (" AND pilot IS NOT TRUE" if not include_pilot else "")
                + " ORDER BY received_date DESC NULLS LAST LIMIT 150",
                {"h": all_handles_list, "n": exact_nums, "rh": receipt_handles},
                withheld_out=withheld,
            )

            # 3. Supplier invoices (exact po_number match + word-bounded description mention for carrier/broker bills)
            inv_clauses = ["po_number = ANY(%(n)s)"]
            inv_params: dict[str, Any] = {"n": exact_nums}
            if word_re and len(pos) <= 5:
                inv_clauses.append("(description IS NOT NULL AND description ~* %(re)s)")
                inv_params["re"] = word_re
            invoices = _fetch_dicts(
                pg,
                "SELECT supplier, supplier_code, document_number, document_type, document_date, "
                "due_date, original_amount, original_amount_currency, amount_due, "
                "amount_due_currency, paid, po_number, description, vendor_group, payee_class, "
                "handle, withheld FROM supplier_invoices "
                f"WHERE ({' OR '.join(inv_clauses)})"
                + (" AND pilot IS NOT TRUE" if not include_pilot else "")
                + " ORDER BY document_date DESC NULLS LAST LIMIT 100",
                inv_params,
                withheld_out=withheld,
            )
            po_suppliers_low = {str(r.get("supplier") or "").strip().lower() for r in pos if r.get("supplier")}
            supplier_bills: list[dict[str, Any]] = []
            freight_ap_bills: list[dict[str, Any]] = []
            for inv in invoices:
                _annotate_invoice_payment(inv)
                inv_sup = str(inv.get("supplier") or "").strip().lower()
                is_expense_or_other = (
                    inv.get("payee_class") == "expense"
                    or (po_suppliers_low and inv_sup and not any(s in inv_sup or inv_sup in s for s in po_suppliers_low))
                )
                inv["match_basis"] = "po_number" if inv.get("po_number") in exact_nums else "description_mention"
                if is_expense_or_other:
                    freight_ap_bills.append(inv)
                else:
                    supplier_bills.append(inv)

            # 4. Freight bills (linked by po_handle, linked chain FreightBill handles, or word-bounded po_reference)
            fb_handles = [c["handle"] for c in linked_chain if c.get("type") == "FreightBill"]
            fb_clauses = ["po_handle = ANY(%(h)s)"]
            fb_params: dict[str, Any] = {"h": all_handles_list}
            if fb_handles:
                fb_clauses.append("handle = ANY(%(fbh)s)")
                fb_params["fbh"] = fb_handles
            if word_re and len(pos) <= 5:
                fb_clauses.append("(po_reference IS NOT NULL AND po_reference ~* %(re)s)")
                fb_params["re"] = word_re
            freight_bills = _fetch_dicts(
                pg,
                "SELECT bill_number, tracking_number, carrier, shipper, consignee, status, "
                "bill_date, ship_date, eta, amount, amount_currency, po_reference, incoterm, "
                "po_handle, order_handle, source_systems, handle, withheld "
                f"FROM freight_bills WHERE {' OR '.join(fb_clauses)} "
                "ORDER BY bill_date DESC NULLS LAST LIMIT 80",
                fb_params,
                withheld_out=withheld,
            )

            # 5. Structured PO events from mail (OFFSET 0 prevents slow per-row pushdown into mail view)
            po_events: list[dict[str, Any]] = []
            has_ev = pg.execute("SELECT to_regclass('po_events') IS NOT NULL").fetchone()
            if has_ev and has_ev[0]:
                po_events = _fetch_dicts(
                    pg,
                    "SELECT po_handle, kind, event_date, eta_means, supplier_ref, carrier, "
                    "tracking, bol, invoice_number, amount, currency, quote, attachment, "
                    "attachment_handle, confidence, said_at, sender, subject, handle, withheld "
                    "FROM (SELECT * FROM po_events OFFSET 0) ev "
                    "WHERE po_handle = ANY(%(h)s::text[]) "
                    "ORDER BY said_at DESC NULLS LAST LIMIT 60",
                    {"h": all_handles_list},
                    withheld_out=withheld,
                )

            # 6. ACL-filtered linked emails & Teams messages
            emails = _fetch_dicts(
                pg,
                "SELECT received_at, received_date, sender, subject, "
                f"left(said, {_MAX_SNIPPET}) AS snippet, attachments, handle, withheld "
                "FROM emails WHERE records && %(h)s::text[] AND NOT is_bulk "
                "ORDER BY received_at DESC LIMIT 30",
                {"h": all_handles_list},
                withheld_out=withheld,
            )
            email_handles = [e["handle"] for e in emails if e.get("handle")]
            email_msg_refs = sorted({m for eh in email_handles if (m := _extract_msg_ref(eh))})

            teams = _fetch_dicts(
                pg,
                "SELECT created_at, created_date, author, chat_topic, "
                f"left(said, {_MAX_SNIPPET}) AS snippet, handle, withheld "
                "FROM teams_messages WHERE records && %(h)s::text[] "
                "ORDER BY created_at DESC LIMIT 20",
                {"h": all_handles_list},
                withheld_out=withheld,
            )

            # 7. Linked attachments (GIN records && and B-tree message_ref = ANY) + fast parent email lookup
            raw_atts = _fetch_dicts(
                pg,
                "SELECT name, extension, size, handle, withheld FROM attachments "
                "WHERE records && %(h)s::text[] LIMIT 40",
                {"h": all_handles_list},
                withheld_out=withheld,
            )
            if email_msg_refs:
                seen_att_h = {a["handle"] for a in raw_atts if a.get("handle")}
                more_atts = _fetch_dicts(
                    pg,
                    "SELECT name, extension, size, handle, withheld FROM attachments "
                    "WHERE message_ref = ANY(%(mr)s) LIMIT 40",
                    {"mr": email_msg_refs},
                    withheld_out=withheld,
                )
                for a in more_atts:
                    if a.get("handle") and a["handle"] not in seen_att_h:
                        seen_att_h.add(a["handle"])
                        raw_atts.append(a)
            attachments = _enrich_attachments_with_emails(pg, raw_atts, withheld)[:40]

            # Surface any matching BC-only (pilot=true) POs transparently when include_pilot=False
            pilot_extra: list[dict[str, Any]] = []
            if not include_pilot:
                p_clauses = ["pilot IS TRUE"]
                if handle:
                    p_clauses.append("handle = %(handle)s")
                if po:
                    p_clauses.append("(po_number = ANY(%(spellings)s) OR supplier_po_number = ANY(%(spellings)s))")
                if supplier:
                    p_clauses.append("supplier ILIKE %(supplier)s")
                if eff_status != "all":
                    p_clauses.append("status = %(status)s")
                try:
                    with pg.transaction():
                        pilot_extra = _fetch_dicts(
                            pg,
                            "SELECT po_number, supplier_po_number, supplier, order_date, "
                            "requested_date, status, verdict, days_late, total, total_currency, "
                            "source_systems, pilot, handle, withheld FROM purchase_orders "
                            f"WHERE {' AND '.join(p_clauses)} "
                            "ORDER BY order_date DESC NULLS LAST, handle LIMIT 21",
                            params,
                            withheld_out=withheld,
                        )
                except Exception:  # noqa: BLE001 - optional breakdown on stub DBs
                    pilot_extra = []
            pilot_truncated = len(pilot_extra) > 20
            if pilot_truncated:
                pilot_extra = pilot_extra[:20]

            paid_bill_n = sum(1 for b in supplier_bills if str(b.get("payment_status") or "").startswith("paid"))
            open_bill_n = sum(
                1 for b in supplier_bills
                if str(b.get("payment_status") or "").startswith("open")
                or str(b.get("payment_status") or "") == "unpaid"
            )
            as_of = next((r.get("as_of") for r in pos if r.get("as_of")), None)
            summary = {
                "po_count": len(pos),
                "pilot_po_count": len(pilot_extra),
                **({"pilot_truncated": True} if pilot_truncated else {}),
                "line_count": len(lines),
                "receipt_count": len(receipts),
                "supplier_invoice_count": len(supplier_bills),
                "supplier_paid_invoice_count": paid_bill_n,
                "supplier_open_invoice_count": open_bill_n,
                "freight_bill_count": len(freight_bills),
                "freight_carrier_ap_count": len(freight_ap_bills),
                "linked_email_count": len(emails),
                "linked_teams_count": len(teams),
                "attachment_count": len(attachments),
                "po_events_count": len(po_events),
                "po_totals_by_currency": _sum_by_currency(pos, "total", "total_currency"),
                **({"pilot_totals_by_currency": _sum_by_currency(pilot_extra, "total", "total_currency")}
                   if pilot_extra else {}),
                "supplier_invoiced_by_currency": _sum_by_currency(
                    supplier_bills, "original_amount", "original_amount_currency"
                ),
                "supplier_amount_due_by_currency": _sum_by_currency(
                    supplier_bills, "amount_due", "amount_due_currency"
                ),
                "freight_bills_by_currency": _sum_by_currency(freight_bills, "amount", "amount_currency"),
                "freight_ap_by_currency": _sum_by_currency(
                    freight_ap_bills, "original_amount", "original_amount_currency"
                ),
            }
            return {
                "ok": True,
                "as_of": as_of,
                "summary": summary,
                "purchase_orders": pos,
                **({"pilot_purchase_orders": pilot_extra} if pilot_extra else {}),
                "lines": lines,
                "receipts": receipts,
                "receipt_lines": receipt_lines,
                "supplier_invoices": supplier_bills,
                "freight_and_customs": {
                    "freight_bills": freight_bills,
                    "carrier_broker_ap_invoices": freight_ap_bills,
                    "linked_chain_records": linked_chain[:40],
                },
                "po_events": po_events,
                "emails": emails,
                "teams_messages": teams,
                "attachments": attachments,
                "withheld_columns": sorted(withheld),
                "partial": bool(withheld),
            }

        return _finalize_package(self._run_scoped(actor, work), PO_PACKAGE)

    # ------------------------------------------------------------------ 2. party_relationship_brief

    def _party_relationship_brief(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        party = _clean_str(args, "party", max_len=160)
        raw_parties = args.get("parties")
        parties: list[str] = []
        if raw_parties is not None:
            if not isinstance(raw_parties, list) or not 1 <= len(raw_parties) <= 30:
                raise _bad("parties must be a list of 1..30 names, codes, or handles")
            for p in raw_parties:
                if not isinstance(p, str) or not p.strip():
                    raise _bad("each item in parties must be a non-empty string")
                parties.append(p.strip()[:160])
        if party and party not in parties:
            parties.insert(0, party)
        overdue_customers = bool(args.get("overdue_customers", False))
        overdue_suppliers = bool(args.get("overdue_suppliers", False))
        role = _clean_str(args, "role", max_len=20)
        if role and role not in ("customer", "supplier", "both"):
            raise _bad("role must be customer, supplier, or both")
        if not parties and not overdue_customers and not overdue_suppliers:
            raise _bad("provide party, parties, overdue_customers=true, or overdue_suppliers=true")
        min_days = args.get("min_days_overdue")
        if min_days is not None and (type(min_days) is not int or min_days < 0 or min_days > 10000):
            raise _bad("min_days_overdue must be an integer 0..10000")
        min_days_eff = 1 if min_days is None else min_days
        include_contact = bool(args.get("include_contact", True))
        limit = _clean_limit(args, default=25, maximum=100)

        want_customers = (
            overdue_customers
            or (role in (None, "both", "customer") and not overdue_suppliers)
            or role == "customer"
        )
        want_suppliers = (
            overdue_suppliers
            or (role in (None, "both", "supplier") and not overdue_customers)
            or role == "supplier"
        )

        def work(pg: Any) -> dict[str, Any]:
            withheld: set[str] = set()
            internal_doms = _internal_domains(pg) if include_contact else []
            out_customers: list[dict[str, Any]] = []
            out_suppliers: list[dict[str, Any]] = []
            total_overdue_customers: int | None = None
            total_overdue_suppliers: int | None = None

            if want_customers:
                cust_profiles, total_overdue_customers = self._load_customers(
                    pg, parties=parties, overdue_only=overdue_customers,
                    min_days=min_days_eff, limit=limit, withheld=withheld,
                )
                if cust_profiles:
                    out_customers = self._enrich_customers(
                        pg, cust_profiles, include_contact=include_contact,
                        internal_doms=internal_doms, withheld=withheld,
                    )

            if want_suppliers:
                supp_profiles, total_overdue_suppliers = self._load_suppliers(
                    pg, parties=parties, overdue_only=overdue_suppliers,
                    min_days=min_days_eff, limit=limit, withheld=withheld,
                )
                if supp_profiles:
                    out_suppliers = self._enrich_suppliers(
                        pg, supp_profiles, include_contact=include_contact,
                        internal_doms=internal_doms, withheld=withheld,
                    )

            today_row = pg.execute("SELECT current_date").fetchone()
            today_iso = today_row[0].isoformat() if today_row and today_row[0] else bv.today().isoformat()
            res: dict[str, Any] = {
                "ok": True,
                "as_of_date": today_iso,
                "overdue_basis": f"amount_due > 0 AND due_date <= current_date - {min_days_eff} (America/New_York)",
                "customers": out_customers,
                "suppliers": out_suppliers,
                "counts": {
                    "customers_returned": len(out_customers),
                    "suppliers_returned": len(out_suppliers),
                    **({"total_overdue_customers": total_overdue_customers} if total_overdue_customers is not None else {}),
                    **({"total_overdue_suppliers": total_overdue_suppliers} if total_overdue_suppliers is not None else {}),
                },
                "withheld_columns": sorted(withheld),
                "partial": bool(withheld),
            }
            if include_contact:
                res["contact_note"] = (
                    "Last contact reflects ACL-filtered non-bulk emails and Teams messages linked "
                    "to each party's handles (or customer/supplier email domain when no handle link exists)."
                )
            return res

        return _finalize_package(self._run_scoped(actor, work), PARTY_BRIEF)

    def _load_customers(
        self, pg: Any, *, parties: Sequence[str], overdue_only: bool,
        min_days: int, limit: int, withheld: set[str],
    ) -> tuple[list[dict[str, Any]], int | None]:
        total_overdue: int | None = None
        if overdue_only and not parties:
            cnt = pg.execute(
                "SELECT count(DISTINCT customer_handle) FROM customer_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int",
                {"d": min_days},
            ).fetchone()
            total_overdue = int(cnt[0] or 0) if cnt else 0
            ranked = _fetch_dicts(
                pg,
                "SELECT customer_handle, max(customer) AS customer, "
                "sum(amount_due) AS sort_amt, min(due_date) AS oldest_due "
                "FROM customer_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int "
                "GROUP BY customer_handle "
                "ORDER BY sort_amt DESC NULLS LAST, oldest_due ASC NULLS LAST "
                "LIMIT %(lim)s",
                {"d": min_days, "lim": limit},
            )
            handles = [r["customer_handle"] for r in ranked if r.get("customer_handle")]
            if not handles:
                return [], total_overdue
            profs = _fetch_dicts(
                pg,
                "SELECT name, customer_code, chain, currency, email, phone, contact_person, "
                "salesperson, credit_limit, credit_limit_currency, blocked, party_handles, "
                "source_systems, handle, withheld FROM customers WHERE handle = ANY(%(h)s)",
                {"h": handles},
                withheld_out=withheld,
            )
            by_h = {p["handle"]: p for p in profs if p.get("handle")}
            ordered = []
            for r in ranked:
                h = r.get("customer_handle")
                if h in by_h:
                    ordered.append(by_h[h])
                elif h:
                    ordered.append({"name": r.get("customer"), "handle": h, "party_handles": [h]})
            return ordered, total_overdue

        # Named parties lookup
        pats = [f"%{p}%" for p in parties]
        exact = list(parties)
        profs = _fetch_dicts(
            pg,
            "SELECT name, customer_code, chain, currency, email, phone, contact_person, "
            "salesperson, credit_limit, credit_limit_currency, blocked, party_handles, "
            "source_systems, handle, withheld FROM customers "
            "WHERE handle = ANY(%(ex)s) OR customer_code = ANY(%(ex)s) "
            "OR name ILIKE ANY(%(pats)s) OR chain ILIKE ANY(%(pats)s) "
            "ORDER BY name LIMIT %(lim)s",
            {"ex": exact, "pats": pats, "lim": limit},
            withheld_out=withheld,
        )
        return profs, total_overdue

    def _load_suppliers(
        self, pg: Any, *, parties: Sequence[str], overdue_only: bool,
        min_days: int, limit: int, withheld: set[str],
    ) -> tuple[list[dict[str, Any]], int | None]:
        total_overdue: int | None = None
        if overdue_only and not parties:
            cnt = pg.execute(
                "SELECT count(DISTINCT supplier_handle) FROM supplier_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int",
                {"d": min_days},
            ).fetchone()
            total_overdue = int(cnt[0] or 0) if cnt else 0
            ranked = _fetch_dicts(
                pg,
                "SELECT supplier_handle, max(supplier) AS supplier, "
                "sum(amount_due) AS sort_amt, min(due_date) AS oldest_due "
                "FROM supplier_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int "
                "GROUP BY supplier_handle "
                "ORDER BY sort_amt DESC NULLS LAST, oldest_due ASC NULLS LAST "
                "LIMIT %(lim)s",
                {"d": min_days, "lim": limit},
            )
            handles = [r["supplier_handle"] for r in ranked if r.get("supplier_handle")]
            if not handles:
                return [], total_overdue
            profs = _fetch_dicts(
                pg,
                "SELECT name, supplier_code, currency, status, blocked, supplier_type, "
                "incoterms, lead_time_days, email, phone, party_handles, source_systems, "
                "handle, withheld FROM suppliers WHERE handle = ANY(%(h)s)",
                {"h": handles},
                withheld_out=withheld,
            )
            by_h = {p["handle"]: p for p in profs if p.get("handle")}
            ordered = []
            for r in ranked:
                h = r.get("supplier_handle")
                if h in by_h:
                    ordered.append(by_h[h])
                elif h:
                    ordered.append({"name": r.get("supplier"), "handle": h, "party_handles": [h]})
            return ordered, total_overdue

        pats = [f"%{p}%" for p in parties]
        exact = list(parties)
        profs = _fetch_dicts(
            pg,
            "SELECT name, supplier_code, currency, status, blocked, supplier_type, "
            "incoterms, lead_time_days, email, phone, party_handles, source_systems, "
            "handle, withheld FROM suppliers "
            "WHERE handle = ANY(%(ex)s) OR supplier_code = ANY(%(ex)s) "
            "OR name ILIKE ANY(%(pats)s) "
            "ORDER BY name LIMIT %(lim)s",
            {"ex": exact, "pats": pats, "lim": limit},
            withheld_out=withheld,
        )
        return profs, total_overdue

    def _enrich_customers(
        self, pg: Any, profiles: list[dict[str, Any]], *, include_contact: bool,
        internal_doms: list[str], withheld: set[str],
    ) -> list[dict[str, Any]]:
        handles = [p["handle"] for p in profiles if p.get("handle")]
        ph_map = {
            p["handle"]: sorted(set([*(p.get("party_handles") or ()), p["handle"]]))
            for p in profiles if p.get("handle")
        }
        all_ph = sorted({h for hs in ph_map.values() for h in hs})

        # Open & overdue balances
        bals = _fetch_dicts(
            pg,
            "SELECT customer_handle, document_number, document_type, document_date, due_date, "
            "amount_due, amount_due_currency, original_amount, original_amount_currency, "
            "CASE WHEN amount_due > 0 AND due_date < current_date "
            "     THEN (current_date - due_date) ELSE 0 END AS live_days_overdue, "
            "order_number, customer_po, handle, withheld "
            "FROM customer_balances WHERE customer_handle = ANY(%(h)s) AND amount_due != 0 "
            "ORDER BY due_date ASC NULLS LAST",
            {"h": handles},
            withheld_out=withheld,
        )
        bals_by_c: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for b in bals:
            bals_by_c[b["customer_handle"]].append(b)

        # Open sales orders (governed: of_record=true, excluding quotes)
        orders = _fetch_dicts(
            pg,
            "SELECT customer_handle, order_number, customer_po, order_date, required_date, "
            "status, open_state, days_late, value, value_currency, handle, withheld "
            "FROM sales_orders "
            "WHERE customer_handle = ANY(%(h)s) AND status = 'open' "
            "AND of_record = true AND order_type IS DISTINCT FROM 'quote' "
            "ORDER BY required_date ASC NULLS LAST, order_date DESC NULLS LAST LIMIT 200",
            {"h": handles},
            withheld_out=withheld,
        )
        orders_by_c: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for o in orders:
            orders_by_c[o["customer_handle"]].append(o)

        # Recent shipments
        ships = _fetch_dicts(
            pg,
            "SELECT customer_handle, shipment_number, ship_date, order_number, required_date, "
            "on_time, days_late, carrier, status, handle, withheld "
            "FROM shipments WHERE customer_handle = ANY(%(h)s) AND pilot IS NOT TRUE "
            "ORDER BY ship_date DESC NULLS LAST LIMIT 100",
            {"h": handles},
            withheld_out=withheld,
        )
        ships_by_c: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in ships:
            ships_by_c[s["customer_handle"]].append(s)

        # Last contact (inbound email, outbound email, Teams) via single GIN-indexed batch
        last_in, last_out, last_teams = (
            self._batch_last_contact(pg, "customers", all_ph, internal_doms, withheld)
            if include_contact and all_ph else ({}, {}, {})
        )

        out: list[dict[str, Any]] = []
        for p in profiles:
            h = p["handle"]
            cb = bals_by_c.get(h, [])
            overdue_docs = [b for b in cb if int(b.get("live_days_overdue") or 0) > 0]
            oldest_due = min((b["due_date"] for b in overdue_docs if b.get("due_date")), default=None)
            max_overdue = max((int(b["live_days_overdue"]) for b in overdue_docs), default=0)
            entry: dict[str, Any] = {
                "name": p.get("name"),
                "customer_code": p.get("customer_code"),
                "chain": p.get("chain"),
                "currency": p.get("currency"),
                "email": p.get("email"),
                "contact_person": p.get("contact_person"),
                "salesperson": p.get("salesperson"),
                "blocked": p.get("blocked"),
                "handle": h,
                "balances": {
                    "open_doc_count": len(cb),
                    "overdue_doc_count": len(overdue_docs),
                    "open_total_by_currency": _sum_by_currency(cb, "amount_due", "amount_due_currency"),
                    "overdue_total_by_currency": _sum_by_currency(overdue_docs, "amount_due", "amount_due_currency"),
                    "oldest_overdue_due_date": oldest_due,
                    "max_days_overdue": max_overdue,
                    "top_overdue_invoices": overdue_docs[:10],
                },
                "open_sales_orders": {
                    "count": len(orders_by_c.get(h, [])),
                    "total_by_currency": _sum_by_currency(orders_by_c.get(h, []), "value", "value_currency"),
                    "orders": orders_by_c.get(h, [])[:10],
                },
                "recent_shipments": ships_by_c.get(h, [])[:5],
            }
            if include_contact:
                entry["last_contact"] = self._pick_party_contact(
                    ph_map.get(h, [h]), last_in, last_out, last_teams
                )
            out.append(entry)
        return out

    def _enrich_suppliers(
        self, pg: Any, profiles: list[dict[str, Any]], *, include_contact: bool,
        internal_doms: list[str], withheld: set[str],
    ) -> list[dict[str, Any]]:
        handles = [p["handle"] for p in profiles if p.get("handle")]
        ph_map = {
            p["handle"]: sorted(set([*(p.get("party_handles") or ()), p["handle"]]))
            for p in profiles if p.get("handle")
        }
        all_ph = sorted({h for hs in ph_map.values() for h in hs})

        bals = _fetch_dicts(
            pg,
            "SELECT supplier_handle, document_number, document_type, document_date, due_date, "
            "amount_due, amount_due_currency, original_amount, original_amount_currency, "
            "CASE WHEN amount_due > 0 AND due_date < current_date "
            "     THEN (current_date - due_date) ELSE 0 END AS live_days_overdue, "
            "po_number, payee_class, handle, withheld "
            "FROM supplier_balances WHERE supplier_handle = ANY(%(h)s) AND amount_due != 0 "
            "ORDER BY due_date ASC NULLS LAST",
            {"h": handles},
            withheld_out=withheld,
        )
        bals_by_s: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for b in bals:
            bals_by_s[b["supplier_handle"]].append(b)

        pos = _fetch_dicts(
            pg,
            "SELECT supplier_handle, po_number, supplier_po_number, order_date, requested_date, "
            "promised_date, status, verdict, days_late, total, total_currency, handle, withheld "
            "FROM purchase_orders "
            "WHERE supplier_handle = ANY(%(h)s) AND status = 'open' AND pilot IS NOT TRUE "
            "ORDER BY order_date DESC NULLS LAST LIMIT 200",
            {"h": handles},
            withheld_out=withheld,
        )
        pos_by_s: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for o in pos:
            pos_by_s[o["supplier_handle"]].append(o)

        last_in, last_out, last_teams = (
            self._batch_last_contact(pg, "suppliers", all_ph, internal_doms, withheld)
            if include_contact and all_ph else ({}, {}, {})
        )

        out: list[dict[str, Any]] = []
        for p in profiles:
            h = p["handle"]
            sb = bals_by_s.get(h, [])
            overdue_docs = [b for b in sb if int(b.get("live_days_overdue") or 0) > 0]
            oldest_due = min((b["due_date"] for b in overdue_docs if b.get("due_date")), default=None)
            max_overdue = max((int(b["live_days_overdue"]) for b in overdue_docs), default=0)
            entry: dict[str, Any] = {
                "name": p.get("name"),
                "supplier_code": p.get("supplier_code"),
                "currency": p.get("currency"),
                "email": p.get("email"),
                "incoterms": p.get("incoterms"),
                "lead_time_days": p.get("lead_time_days"),
                "blocked": p.get("blocked"),
                "handle": h,
                "balances": {
                    "open_doc_count": len(sb),
                    "overdue_doc_count": len(overdue_docs),
                    "open_total_by_currency": _sum_by_currency(sb, "amount_due", "amount_due_currency"),
                    "overdue_total_by_currency": _sum_by_currency(overdue_docs, "amount_due", "amount_due_currency"),
                    "oldest_overdue_due_date": oldest_due,
                    "max_days_overdue": max_overdue,
                    "top_overdue_invoices": overdue_docs[:10],
                },
                "open_purchase_orders": {
                    "count": len(pos_by_s.get(h, [])),
                    "total_by_currency": _sum_by_currency(pos_by_s.get(h, []), "total", "total_currency"),
                    "orders": pos_by_s.get(h, [])[:10],
                },
            }
            if include_contact:
                entry["last_contact"] = self._pick_party_contact(
                    ph_map.get(h, [h]), last_in, last_out, last_teams
                )
            out.append(entry)
        return out

    def _batch_last_contact(
        self, pg: Any, array_col: str, party_handles: list[str],
        internal_doms: list[str], withheld: set[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Single GIN-indexed pass over guarded ``emails`` and ``teams_messages`` returning
        the latest inbound email, latest outbound email, and latest Teams message per party
        handle (100% ACL-filtered)."""
        assert array_col in ("customers", "suppliers")
        mail_rows = _fetch_dicts(
            pg,
            f"WITH matched AS ("
            f"  SELECT unnest(e.{array_col}) AS ph, e.received_at, e.received_date, e.sender, "
            f"         e.sender_domain, e.subject, e.handle, e.withheld, "
            f"         (lower(coalesce(e.sender_domain, '')) = ANY(%(doms)s)) AS is_outbound "
            f"  FROM emails e "
            f"  WHERE e.{array_col} && %(ph)s::text[] AND NOT e.is_bulk"
            f") "
            f"SELECT DISTINCT ON (ph, is_outbound) "
            f"  ph, is_outbound, received_at, received_date, sender, subject, handle, withheld "
            f"FROM matched WHERE ph = ANY(%(ph)s::text[]) "
            f"ORDER BY ph, is_outbound, received_at DESC",
            {"ph": party_handles, "doms": internal_doms},
            withheld_out=withheld,
        )
        last_in: dict[str, dict[str, Any]] = {}
        last_out: dict[str, dict[str, Any]] = {}
        for r in mail_rows:
            ph = r.pop("ph")
            is_out = bool(r.pop("is_outbound"))
            r["direction"] = "outbound" if is_out else "inbound"
            (last_out if is_out else last_in)[ph] = r

        teams_rows = _fetch_dicts(
            pg,
            f"WITH matched AS ("
            f"  SELECT unnest(t.{array_col}) AS ph, t.created_at, t.created_date, t.author, "
            f"         t.chat_topic, left(t.said, 180) AS snippet, t.handle, t.withheld "
            f"  FROM teams_messages t "
            f"  WHERE t.{array_col} && %(ph)s::text[]"
            f") "
            f"SELECT DISTINCT ON (ph) "
            f"  ph, created_at, created_date, author, chat_topic, snippet, handle, withheld "
            f"FROM matched WHERE ph = ANY(%(ph)s::text[]) "
            f"ORDER BY ph, created_at DESC",
            {"ph": party_handles},
            withheld_out=withheld,
        )
        last_teams = {r.pop("ph"): r for r in teams_rows}
        return last_in, last_out, last_teams

    @staticmethod
    def _pick_party_contact(
        handles: Sequence[str],
        last_in: Mapping[str, dict[str, Any]],
        last_out: Mapping[str, dict[str, Any]],
        last_teams: Mapping[str, dict[str, Any]],
    ) -> dict[str, Any]:
        def newest(book: Mapping[str, dict[str, Any]], ts_key: str) -> dict[str, Any] | None:
            cands = [book[h] for h in handles if h in book]
            return max(cands, key=lambda r: str(r.get(ts_key) or "")) if cands else None

        em_in = newest(last_in, "received_at")
        em_out = newest(last_out, "received_at")
        tm = newest(last_teams, "created_at")
        all_dates = [
            (str(em_in.get("received_date") or ""), "email_inbound", em_in) if em_in else None,
            (str(em_out.get("received_date") or ""), "email_outbound", em_out) if em_out else None,
            (str(tm.get("created_date") or ""), "teams", tm) if tm else None,
        ]
        present = [x for x in all_dates if x and x[0]]
        latest = max(present, key=lambda x: x[0]) if present else None
        return {
            "most_recent_date": latest[0] if latest else None,
            "most_recent_channel": latest[1] if latest else None,
            "last_inbound_email": em_in,
            "last_outbound_email": em_out,
            "last_teams_message": tm,
        }

    # ------------------------------------------------------------------ 3. shipment_cost_package

    def _shipment_cost_package(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        po = _clean_str(args, "po", max_len=80)
        order = _clean_str(args, "order", max_len=80)
        shipment = _clean_str(args, "shipment", max_len=80)
        party = _clean_str(args, "party", max_len=160)
        carrier = _clean_str(args, "carrier", max_len=160)
        shipper = _clean_str(args, "shipper", max_len=160)
        customer = _clean_str(args, "customer", max_len=160)
        person = _clean_str(args, "person", max_len=120)
        destination = _clean_str(args, "destination", max_len=120)
        keywords = _clean_str(args, "keywords", max_len=160)
        include_docs = bool(args.get("include_documents", True))
        since = _clean_date(args, "since")
        until = _clean_date(args, "until")
        limit = _clean_limit(args, default=50, maximum=100)
        if not any((po, order, shipment, party, carrier, shipper, customer, person, since)):
            raise _bad(
                "provide at least one filter: po, order, shipment, party, carrier, "
                "shipper, customer, person, or since"
            )

        def work(pg: Any) -> dict[str, Any]:
            withheld: set[str] = set()
            po_spellings = _po_spellings(po) if po else []
            po_digits = [_po_digits(po)] if po and _po_digits(po) else []
            po_re = _word_bounded_digit_regex(po_digits) if po_digits else None
            cust_filter = customer or party
            shipper_filter = shipper or party
            party_names = [x for x in dict.fromkeys((party, shipper, customer)) if x]

            # 1. Shipments
            s_where = ["pilot IS NOT TRUE"]
            s_params: dict[str, Any] = {"lim": limit}
            if shipment:
                s_where.append("(shipment_number ILIKE %(sh)s OR tracking_number ILIKE %(sh)s)")
                s_params["sh"] = f"%{shipment}%"
            if order:
                s_where.append("order_number ILIKE %(ord)s")
                s_params["ord"] = f"%{order}%"
            if po:
                s_where.append("customer_po = ANY(%(pos)s)")
                s_params["pos"] = po_spellings
            if cust_filter:
                s_where.append("(customer ILIKE %(pt)s OR customer_chain ILIKE %(pt)s)")
                s_params["pt"] = f"%{cust_filter}%"
            if carrier:
                s_where.append("carrier ILIKE %(car)s")
                s_params["car"] = f"%{carrier}%"
            if since:
                s_where.append("ship_date >= %(since)s::date")
                s_params["since"] = since
            if until:
                s_where.append("ship_date <= %(until)s::date")
                s_params["until"] = until
            shipments = (
                _fetch_dicts(
                    pg,
                    "SELECT shipment_number, ship_date, delivery_date, status, carrier, "
                    "tracking_number, freight_cost, freight_cost_currency, total_units, customer_po, "
                    "order_number, order_date, required_date, required_date_note, on_time, days_late, "
                    "customer, customer_chain, order_handle, customer_handle, handle, withheld "
                    f"FROM shipments WHERE {' AND '.join(s_where)} "
                    "ORDER BY ship_date DESC NULLS LAST LIMIT %(lim)s",
                    s_params,
                    withheld_out=withheld,
                )
                if any((shipment, order, po, cust_filter, carrier, since)) else []
            )

            # 2. Freight bills
            fb_where: list[str] = []
            fb_params: dict[str, Any] = {"lim": limit}
            if po_re:
                fb_where.append("po_reference ~* %(pore)s")
                fb_params["pore"] = po_re
            if shipment:
                fb_where.append("(bill_number ILIKE %(sh)s OR tracking_number ILIKE %(sh)s)")
                fb_params["sh"] = f"%{shipment}%"
            if carrier:
                fb_where.append("carrier ILIKE %(car)s")
                fb_params["car"] = f"%{carrier}%"
            if party_names:
                fb_where.append(
                    "(shipper ILIKE ANY(%(pts)s) OR consignee ILIKE ANY(%(pts)s) "
                    "OR carrier ILIKE ANY(%(pts)s))"
                )
                fb_params["pts"] = [f"%{x}%" for x in party_names]
            if since:
                fb_where.append("coalesce(bill_date, ship_date) >= %(since)s::date")
                fb_params["since"] = since
            if until:
                fb_where.append("coalesce(bill_date, ship_date) <= %(until)s::date")
                fb_params["until"] = until
            freight_bills = (
                _fetch_dicts(
                    pg,
                    "SELECT bill_number, tracking_number, carrier, shipper, consignee, status, "
                    "bill_date, ship_date, eta, amount, amount_currency, po_reference, incoterm, "
                    "po_handle, order_handle, handle, withheld "
                    f"FROM freight_bills WHERE {' AND '.join(fb_where)} "
                    "ORDER BY coalesce(bill_date, ship_date) DESC NULLS LAST LIMIT %(lim)s",
                    fb_params,
                    withheld_out=withheld,
                )
                if fb_where else []
            )

            # 3. Carrier / broker / freight AP invoices (supplier_invoices)
            ap_where = ["pilot IS NOT TRUE"]
            ap_params: dict[str, Any] = {"lim": limit}
            if carrier:
                ap_where.append("supplier ILIKE %(car)s")
                ap_params["car"] = f"%{carrier}%"
            elif shipper_filter:
                ap_where.append("(supplier ILIKE %(pt)s OR description ILIKE %(pt)s)")
                ap_params["pt"] = f"%{shipper_filter}%"
            if po_spellings:
                if po_re:
                    ap_where.append("(po_number = ANY(%(pos)s) OR description ~* %(pore)s)")
                    ap_params["pore"] = po_re
                else:
                    ap_where.append("po_number = ANY(%(pos)s)")
                ap_params["pos"] = po_spellings
            if order:
                ap_where.append("description ILIKE %(ord)s")
                ap_params["ord"] = f"%{order}%"
            if since:
                ap_where.append("document_date >= %(since)s::date")
                ap_params["since"] = since
            if until:
                ap_where.append("document_date <= %(until)s::date")
                ap_params["until"] = until
            # Avoid scanning all AP invoices if only date window was provided
            freight_ap = (
                _fetch_dicts(
                    pg,
                    "SELECT supplier, supplier_code, document_number, document_type, document_date, "
                    "due_date, original_amount, original_amount_currency, amount_due, "
                    "amount_due_currency, paid, po_number, description, payee_class, handle, withheld "
                    f"FROM supplier_invoices WHERE {' AND '.join(ap_where)} "
                    "ORDER BY document_date DESC NULLS LAST LIMIT %(lim)s",
                    ap_params,
                    withheld_out=withheld,
                )
                if any((carrier, shipper_filter, po, order)) else []
            )

            # 3b. Related inbound purchase orders & item lines (links inbound supplier pickups to items)
            related_pos: list[dict[str, Any]] = []
            if shipper_filter or po_spellings:
                po_w = ["pilot IS NOT TRUE"]
                po_p: dict[str, Any] = {"lim": min(limit, 30)}
                if po_spellings:
                    po_w.append("po_number = ANY(%(pos)s)")
                    po_p["pos"] = po_spellings
                elif shipper_filter:
                    po_w.append("supplier ILIKE %(sup)s")
                    po_p["sup"] = f"%{shipper_filter}%"
                if since:
                    po_w.append("expected_date >= %(since)s::date")
                    po_p["since"] = since
                if until:
                    po_w.append("expected_date <= %(until)s::date")
                    po_p["until"] = until
                try:
                    with pg.transaction():
                        related_pos = _fetch_dicts(
                            pg,
                            "SELECT po_number, supplier, item_code, description, ordered_quantity, "
                            "received_quantity, uom, po_status, expected_date, source_systems, "
                            "po_handle, handle, withheld "
                            f"FROM purchase_order_lines WHERE {' AND '.join(po_w)} "
                            "ORDER BY expected_date DESC NULLS LAST LIMIT %(lim)s",
                            po_p,
                            withheld_out=withheld,
                        )
                except Exception:  # noqa: BLE001 - optional enrichment on minimal fixtures
                    related_pos = []

            # 4. Carrier/shipping emails & linked shipping documents via indexed GIN/mentions lookups
            # (never a non-leakproof split_part join across all attachments on a guarded view!)
            carrier_emails: list[dict[str, Any]] = []
            shipping_docs: list[dict[str, Any]] = []
            if include_docs and any((po, order, shipment, party, carrier, shipper, customer, person, keywords)):
                raw_atts: list[dict[str, Any]] = []
                seen_att_h: set[str] = set()
                # Resolve carrier / party / shipper / customer to party_handles for fast GIN lookups
                sup_handles: list[str] = []
                cust_handles: list[str] = []
                name_queries = [x for x in dict.fromkeys((carrier, party, shipper, customer)) if x]
                if name_queries:
                    npats = [f"%{x}%" for x in name_queries]
                    s_profs = _fetch_dicts(
                        pg,
                        "SELECT handle, party_handles FROM suppliers WHERE name ILIKE ANY(%(p)s) LIMIT 15",
                        {"p": npats},
                    )
                    sup_handles = sorted({h for r in s_profs for h in ([*(r.get("party_handles") or ()), r.get("handle")]) if h})
                    c_profs = _fetch_dicts(
                        pg,
                        "SELECT handle, party_handles FROM customers WHERE name ILIKE ANY(%(p)s) OR chain ILIKE ANY(%(p)s) LIMIT 15",
                        {"p": npats},
                    )
                    cust_handles = sorted({h for r in c_profs for h in ([*(r.get("party_handles") or ()), r.get("handle")]) if h})

                date_cond = ""
                em_p: dict[str, Any] = {}
                if since:
                    date_cond += " AND received_date >= %(since)s::date"
                    em_p["since"] = since
                if until:
                    date_cond += " AND received_date <= %(until)s::date"
                    em_p["until"] = until

                cand_handles: list[str] = []
                seen_em_h: set[str] = set()

                def _add_handles(hs: Sequence[Any]) -> None:
                    for h in hs:
                        if isinstance(h, str) and h and h not in seen_em_h:
                            seen_em_h.add(h)
                            cand_handles.append(h)

                # 4a. Fast indexed whole-text mentions() queries for multi-party shipping threads
                # (catches carriers/brokers/shippers/facilitators whose invoices live only in email!)
                from operating.pg import comms_search as _cs
                mention_queries: list[str] = []
                anchor = shipper or party or customer or po or order or shipment
                if carrier and anchor:
                    mention_queries.append(f"{carrier} {anchor}")
                if anchor and destination:
                    mention_queries.append(f"{anchor} {destination}")
                if anchor and person:
                    mention_queries.append(f"{anchor} {person}")
                if anchor and customer and customer != anchor:
                    mention_queries.append(f"{anchor} {customer}")
                if carrier and person:
                    mention_queries.append(f"{carrier} {person}")
                if carrier and not mention_queries:
                    mention_queries.append(f"{carrier} invoice")
                    mention_queries.append(f"{carrier} shipment")
                if keywords and anchor:
                    mention_queries.append(f"{anchor} {keywords}")
                if person and not mention_queries:
                    mention_queries.append(person)
                for mq in dict.fromkeys(mention_queries):
                    try:
                        tsq = _cs.tsquery(mq)
                    except _cs.SearchInputError:
                        continue
                    try:
                        with pg.transaction():
                            row = pg.execute(
                                "SELECT mentions('emails', %(q)s::tsquery)",
                                {"q": tsq},
                            ).fetchone()
                            if row and row[0]:
                                _add_handles(row[0][:80])
                    except Exception:  # noqa: BLE001 - mentions() may not be installed on stub DBs
                        break

                # 4b. Carrier/broker sender or subject narrow lookup (even when not in Sage suppliers)
                if carrier:
                    try:
                        with pg.transaction():
                            row = pg.execute(
                                "SELECT narrow('emails', 'sender', '~~*', %(pat)s::text, "
                                "%(since)s::timestamptz, (%(until)s::date + 1)::timestamptz, NULL)",
                                {"pat": f"%{carrier}%", "since": since, "until": until},
                            ).fetchone()
                            if row and row[0]:
                                _add_handles(row[0][:60])
                    except Exception:  # noqa: BLE001
                        pass

                # 4c. GIN-indexed party_handles lookup on emails (existing fast path)
                if sup_handles:
                    rows = _fetch_dicts(
                        pg,
                        f"SELECT handle FROM emails WHERE suppliers && %(ph)s::text[] AND NOT is_bulk{date_cond} "
                        "ORDER BY received_at DESC LIMIT 80",
                        {**em_p, "ph": sup_handles},
                    )
                    _add_handles([r.get("handle") for r in rows])
                if cust_handles:
                    rows = _fetch_dicts(
                        pg,
                        f"SELECT handle FROM emails WHERE customers && %(ph)s::text[] AND NOT is_bulk{date_cond} "
                        "ORDER BY received_at DESC LIMIT 80",
                        {**em_p, "ph": cust_handles},
                    )
                    _add_handles([r.get("handle") for r in rows])

                # Fetch full guarded email metadata + preview for candidate handles, then rank by relevance
                em_handles_for_docs: list[str] = list(cand_handles)
                if cand_handles:
                    em_rows = _fetch_dicts(
                        pg,
                        f"SELECT handle, subject, sender, to_addresses, cc_addresses, received_at, "
                        f"attachments, left(coalesce(said, ''), 500) AS preview, withheld "
                        f"FROM emails WHERE handle = ANY(%(hs)s::text[]) AND NOT is_bulk{date_cond} "
                        "ORDER BY received_at DESC NULLS LAST LIMIT 120",
                        {**em_p, "hs": cand_handles[:160]},
                        withheld_out=withheld,
                    )
                    inv_rx = re.compile(
                        r"(\$|(?:\b(?:invoice|inv[#\s-]|freight\s+bill|carrier\s+bill|charge|rate|quote|total|amount\s+due|usd|cad)\b))",
                        re.I,
                    )
                    bol_rx = re.compile(r"\b(bol|bill of lading|pickup|pick[\s-]?up|shipment|dispatch|tracking|delivery|pallet|skid)\b", re.I)
                    terms_l = [t.lower() for t in (carrier, shipper, customer, party, destination, person, po, order, shipment, keywords) if t]
                    person_l = person.lower() if person else ""
                    scored: list[tuple[int, str, dict[str, Any]]] = []
                    for r in em_rows:
                        subj = str(r.get("subject") or "")
                        snd = str(r.get("sender") or "")
                        to_l = [str(x) for x in (r.get("to_addresses") or ())]
                        cc_l = [str(x) for x in (r.get("cc_addresses") or ())]
                        prev = str(r.get("preview") or "")
                        blob = f"{subj} {snd} {' '.join(to_l)} {' '.join(cc_l)} {prev}".lower()
                        score = sum(1 for t in terms_l if t in blob)
                        has_inv = bool(inv_rx.search(subj) or inv_rx.search(prev))
                        has_bol = bool(bol_rx.search(subj) or bol_rx.search(prev))
                        if has_inv:
                            score += 1
                        if has_bol:
                            score += 1
                        if terms_l and score == 0:
                            continue
                        p_role: Optional[str] = None
                        if person_l:
                            if person_l in snd.lower():
                                p_role = "sender"
                            elif any(person_l in x.lower() for x in to_l):
                                p_role = "to"
                            elif any(person_l in x.lower() for x in cc_l):
                                p_role = "cc"
                            elif person_l in blob:
                                p_role = "mentioned"
                        entry = {
                            "handle": r.get("handle"),
                            "subject": subj,
                            "sender": snd,
                            "to_addresses": to_l[:8],
                            "cc_addresses": cc_l[:8],
                            "received_at": r.get("received_at"),
                            "attachments": r.get("attachments"),
                            "preview": prev,
                            "has_invoice_or_cost": has_inv,
                            "has_bol_or_pickup": has_bol,
                        }
                        if person_l:
                            entry["person_role"] = p_role
                        scored.append((score, str(r.get("received_at") or ""), entry))
                    # Keep top matches (score desc, newest first)
                    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    carrier_emails = [x[2] for x in scored[:min(limit, 30)]]
                    em_handles_for_docs = [str(e["handle"]) for e in carrier_emails if e.get("handle")] + em_handles_for_docs[:40]

                msg_refs = sorted({m for eh in em_handles_for_docs if (m := _extract_msg_ref(eh))})
                if msg_refs:
                    for a in _fetch_dicts(
                        pg,
                        "SELECT name, extension, size, handle, withheld FROM attachments "
                        "WHERE message_ref = ANY(%(mr)s) LIMIT 120",
                        {"mr": msg_refs},
                        withheld_out=withheld,
                    ):
                        ah = a.get("handle")
                        if ah and ah not in seen_att_h:
                            seen_att_h.add(ah)
                            raw_atts.append(a)
                # Also pull attachments linked directly to matched shipments/freight_bills
                rec_handles = sorted({
                    h for r in (*shipments, *freight_bills)
                    for h in (r.get("handle"), r.get("po_handle"), r.get("order_handle"))
                    if h
                })[:50]
                if rec_handles:
                    for a in _fetch_dicts(
                        pg,
                        "SELECT name, extension, size, handle, withheld FROM attachments "
                        "WHERE records && %(rh)s::text[] LIMIT 60",
                        {"rh": rec_handles},
                        withheld_out=withheld,
                    ):
                        ah = a.get("handle")
                        if ah and ah not in seen_att_h:
                            seen_att_h.add(ah)
                            raw_atts.append(a)
                # Filter to relevant shipping/PO/order/carrier docs in Python (fast, zero full-table scan!)
                sdoc_rx = re.compile(_SHIPPING_DOC_PAT, re.I)
                po_rx = re.compile(po_re, re.I) if po_re else None
                filtered_atts: list[dict[str, Any]] = []
                for a in raw_atts:
                    nm = str(a.get("name") or "")
                    ext = str(a.get("extension") or "").lower()
                    if ext in ("png", "jpg", "jpeg", "gif", "ico", "bmp"):
                        continue
                    if po_rx and not po_rx.search(nm):
                        continue
                    if order and order.lower() not in nm.lower():
                        continue
                    if shipment and shipment.lower() not in nm.lower():
                        continue
                    if not any((po_rx, order, shipment)):
                        if not (sdoc_rx.search(nm) or ext in ("pdf", "xlsx", "xls", "csv")):
                            continue
                    filtered_atts.append(a)
                shipping_docs = _enrich_attachments_with_emails(
                    pg, filtered_atts, withheld, since=since, until=until
                )[:min(limit, 50)]

            # Group carrier AP totals by (supplier, currency) and annotate payment status
            by_vendor: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
            for inv in freight_ap:
                _annotate_invoice_payment(inv)
                raw = inv.get("original_amount")
                if raw is None or raw == "":
                    continue
                try:
                    dec = Decimal(str(raw))
                except Exception:  # noqa: BLE001
                    continue
                by_vendor[str(inv.get("supplier") or "Unknown")][str(inv.get("original_amount_currency") or "UNKNOWN")] += dec
            ap_by_vendor = [
                {
                    "supplier": sup,
                    "totals_by_currency": {c: format(v.quantize(Decimal("0.01")), "f") for c, v in sorted(curs.items())},
                }
                for sup, curs in sorted(by_vendor.items())
            ]

            judged = [s for s in shipments if s.get("on_time") is not None]
            on_time_n = sum(1 for s in judged if s.get("on_time") is True)
            inv_email_n = sum(1 for e in carrier_emails if e.get("has_invoice_or_cost"))
            bol_email_n = sum(1 for e in carrier_emails if e.get("has_bol_or_pickup"))
            billing_note: Optional[str] = None
            if not freight_ap and inv_email_n > 0:
                billing_note = (
                    "No carrier/freight AP invoices matched in ERP payables for these filters; "
                    f"{inv_email_n} email(s) mention invoices, rates, or quotes — open the cited "
                    "emails/attachments with plx.open or plx.read_document to confirm billed amounts."
                )
            summary: dict[str, Any] = {
                "shipment_count": len(shipments),
                "shipments_with_required_date": len(judged),
                "shipments_on_time": on_time_n,
                "shipment_freight_cost_by_currency": _sum_by_currency(
                    shipments, "freight_cost", "freight_cost_currency"
                ),
                "freight_bill_count": len(freight_bills),
                "freight_bills_by_currency": _sum_by_currency(freight_bills, "amount", "amount_currency"),
                "ap_invoice_count": len(freight_ap),
                "ap_invoices_by_currency": _sum_by_currency(
                    freight_ap, "original_amount", "original_amount_currency"
                ),
                "ap_by_vendor": ap_by_vendor,
                "related_po_count": len(related_pos),
                "carrier_email_count": len(carrier_emails),
                "invoice_or_quote_email_count": inv_email_n,
                "pickup_or_bol_email_count": bol_email_n,
                "shipping_document_count": len(shipping_docs),
            }
            if billing_note:
                summary["billing_note"] = billing_note
            return {
                "ok": True,
                "summary": summary,
                "shipments": shipments,
                "freight_bills": freight_bills,
                "freight_ap_invoices": freight_ap,
                "related_purchase_orders": related_pos,
                "carrier_emails": carrier_emails,
                "shipping_documents": shipping_docs,
                "withheld_columns": sorted(withheld),
                "partial": bool(withheld),
            }

        return _finalize_package(self._run_scoped(actor, work), SHIPMENT_COST)

    # ------------------------------------------------------------------ 4. pricing_catalog_brief

    def _pricing_catalog_brief(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        query = _clean_str(args, "query", max_len=160)
        raw_queries = args.get("queries")
        queries: list[str] = []
        if raw_queries is not None:
            if not isinstance(raw_queries, list) or not 1 <= len(raw_queries) <= 15:
                raise _bad("queries must be a list of 1..15 product keywords or item codes")
            for q in raw_queries:
                if not isinstance(q, str) or not q.strip():
                    raise _bad("each entry in queries must be a non-empty string")
                queries.append(q.strip()[:120])
        if query and query not in queries:
            queries.insert(0, query)
        customer = _clean_str(args, "customer", max_len=160)
        ref_customer = _clean_str(args, "reference_customer", max_len=160)
        since = _clean_date(args, "since")
        limit = _clean_limit(args, default=50, maximum=100)
        if not any((queries, customer, ref_customer)):
            raise _bad("provide at least one of query, queries, customer, or reference_customer")

        def work(pg: Any) -> dict[str, Any]:
            withheld: set[str] = set()
            since_eff = since
            if since_eff is None:
                row = pg.execute("SELECT (current_date - interval '18 months')::date").fetchone()
                since_eff = row[0].isoformat() if row and row[0] else (bv.today() - dt.timedelta(days=540)).isoformat()

            # 1. Matching products LEFT JOIN stock
            products: list[dict[str, Any]] = []
            if queries:
                pats = [f"%{q}%" for q in queries]
                products = _fetch_dicts(
                    pg,
                    "SELECT p.item_code, p.name, p.item_type, p.category, p.uom, p.active, "
                    "p.blocked, p.unit_cost, p.unit_cost_currency, p.unit_price, "
                    "p.unit_price_currency, COALESCE(s.on_hand, p.on_hand, 0) AS on_hand, "
                    "COALESCE(s.on_hand_unit, p.on_hand_unit) AS on_hand_unit, "
                    "p.source_systems, p.handle, p.withheld "
                    "FROM products p LEFT JOIN stock s ON s.item_code = p.item_code "
                    "WHERE p.item_code ILIKE ANY(%(pats)s) OR p.name ILIKE ANY(%(pats)s) "
                    "ORDER BY p.active DESC NULLS LAST, p.name LIMIT %(lim)s",
                    {"pats": pats, "lim": limit},
                    withheld_out=withheld,
                )

            def pricing_history(cust_name: str) -> list[dict[str, Any]]:
                clauses = [
                    "(customer ILIKE %(c)s OR customer_chain ILIKE %(c)s)",
                    "invoice_date >= %(since)s::date",
                    "pilot IS NOT TRUE",
                ]
                params: dict[str, Any] = {"c": f"%{cust_name}%", "since": since_eff, "lim": limit}
                if queries:
                    clauses.append("(item_code ILIKE ANY(%(pats)s) OR item_name ILIKE ANY(%(pats)s) OR description ILIKE ANY(%(pats)s))")
                    params["pats"] = [f"%{q}%" for q in queries]
                return _fetch_dicts(
                    pg,
                    "SELECT item_code, max(item_name) AS item_name, quantity_unit, "
                    "unit_price_currency, count(*) AS invoice_lines, sum(quantity) AS total_qty, "
                    "min(unit_price) AS min_unit_price, max(unit_price) AS max_unit_price, "
                    "round(avg(unit_price)::numeric, 4) AS avg_unit_price, "
                    "round(avg(margin_pct)::numeric, 2) AS avg_margin_pct, "
                    "max(invoice_date) AS last_invoiced, "
                    "max(invoice_handle) AS sample_invoice_handle "
                    f"FROM sales_invoice_lines WHERE {' AND '.join(clauses)} "
                    "GROUP BY item_code, quantity_unit, unit_price_currency "
                    "ORDER BY last_invoiced DESC NULLS LAST, invoice_lines DESC LIMIT %(lim)s",
                    params,
                    withheld_out=withheld,
                )

            cust_history = pricing_history(customer) if customer else []
            ref_history = pricing_history(ref_customer) if ref_customer else []

            # 2. Recent quotes
            quote_parties = [p for p in (customer, ref_customer) if p]
            quotes = (
                _fetch_dicts(
                    pg,
                    "SELECT quote_number, quote_kind, party, status, quote_date, valid_until, "
                    "total, total_currency, order_number, handle, withheld "
                    "FROM quotes WHERE party ILIKE ANY(%(pats)s) "
                    "ORDER BY quote_date DESC NULLS LAST LIMIT 40",
                    {"pats": [f"%{p}%" for p in quote_parties]},
                    withheld_out=withheld,
                )
                if quote_parties else []
            )

            # 3. Price-list / quote files in SharePoint & email attachments (GIN party_handles, ACL-filtered)
            doc_pats = [f"%{p}%" for p in quote_parties]
            sp_files: list[dict[str, Any]] = []
            price_attachments: list[dict[str, Any]] = []
            if doc_pats:
                pdoc_rx = re.compile(_PRICING_DOC_PAT, re.I)
                c_profs = _fetch_dicts(
                    pg,
                    "SELECT handle, party_handles FROM customers "
                    "WHERE name ILIKE ANY(%(pats)s) OR chain ILIKE ANY(%(pats)s) LIMIT 20",
                    {"pats": doc_pats},
                )
                c_ph = sorted({h for r in c_profs for h in ([*(r.get("party_handles") or ()), r.get("handle")]) if h})
                if c_ph:
                    raw_sp = _fetch_dicts(
                        pg,
                        "SELECT name, path, modified_date, size, mime_type, handle, withheld "
                        "FROM sharepoint_files WHERE customers && %(ph)s::text[] "
                        "ORDER BY modified_at DESC NULLS LAST LIMIT 60",
                        {"ph": c_ph},
                        withheld_out=withheld,
                    )
                    sp_files = [
                        f for f in raw_sp
                        if pdoc_rx.search(str(f.get("name") or "")) or pdoc_rx.search(str(f.get("path") or ""))
                    ][:25]
                    raw_att = _fetch_dicts(
                        pg,
                        "SELECT name, extension, size, handle, withheld FROM attachments "
                        "WHERE customers && %(ph)s::text[] LIMIT 80",
                        {"ph": c_ph},
                        withheld_out=withheld,
                    )
                    matched_att = [a for a in raw_att if pdoc_rx.search(str(a.get("name") or ""))]
                    price_attachments = _enrich_attachments_with_emails(pg, matched_att, withheld)[:25]

            return {
                "ok": True,
                "pricing_history_since": since_eff,
                "summary": {
                    "product_count": len(products),
                    "customer_pricing_rows": len(cust_history),
                    "reference_customer_pricing_rows": len(ref_history),
                    "quote_count": len(quotes),
                    "price_sheet_file_count": len(sp_files) + len(price_attachments),
                },
                "products": products,
                **({"customer_pricing": {"customer": customer, "items": cust_history}} if customer else {}),
                **({"reference_pricing": {"customer": ref_customer, "items": ref_history}} if ref_customer else {}),
                "quotes": quotes,
                "price_files": {
                    "sharepoint_files": sp_files,
                    "email_attachments": price_attachments,
                },
                "withheld_columns": sorted(withheld),
                "partial": bool(withheld),
            }

        return _finalize_package(self._run_scoped(actor, work), PRICING_BRIEF)


def register(table: dict[str, dict[str, Any]], base: Any) -> PackageTools:
    """Register the 4 general business-answer bundle tools on ``ontology_host.tool_table``."""
    tool = PackageTools(base)
    for name in TOOL_NAMES:
        table[name] = {
            "name": name,
            "handler": lambda arguments, actor, _name=name: tool.call(_name, arguments, actor),
        }
    return tool
