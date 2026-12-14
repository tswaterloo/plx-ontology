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

from operating import measures as _ms
from operating import open_refs
from operating.ontology_tools_identity import ToolError
from operating.po_pilot import bc_pilot_po_sql, pilot_column_sql as _rec_pilot
from operating.pg import business_views as bv, copies_sql as _copies, row_reads, stock_reads

# a BC pilot purchase order, by the one record class (``po_pilot``): every pilot flag, count
# and filter of the purchase order reads below is this expression, never the raw column
_PILOT = bc_pilot_po_sql()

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


def _links(pg: Any, param: str) -> str:
    """SQL: a row's ``records`` name any record of the handles ``%(param)s`` at ANY data
    version (``operating.record_handles``: a reload moves every version, the links keep
    theirs), by the keys ``_with_keys`` adds; exact versions on a store without 0111."""
    from operating import record_handles
    return record_handles.links_name_sql(
        "records", f"%({param}_keys)s::text[]", f"%({param})s::text[]",
        record_handles.keys_function_ready(pg))


def _with_keys(params: dict[str, Any], param: str) -> dict[str, Any]:
    """``params`` with ``<param>_keys``: the record keys of the handles ``params[param]``."""
    from operating.record_handles import record_keys
    return {**params, f"{param}_keys": record_keys(params[param])}


def _fetch_dicts(pg: Any, sql: str, params: Any = None, *, withheld_out: set[str] | None = None) -> list[dict[str, Any]]:
    cur = pg.execute(row_reads.resolve_on(pg, sql), *(() if params is None else (params,)))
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


def _mark_truncated(truncated_sections: list[str], section: str) -> None:
    if section not in truncated_sections:
        truncated_sections.append(section)


# A hang/memory guard on one section's rows, not a display limit: a section is shown whole when
# the result window holds it (``_fit_budget`` cuts by size); one reaching this is still named in
# ``truncated_sections``.
_SECTION_ROWS_GUARD = 5_000


def _fetch_capped(
    pg: Any,
    sql: str,
    params: Mapping[str, Any] | None,
    cap: int,
    *,
    section: str,
    truncated_sections: list[str],
    withheld_out: set[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Run ``sql`` (without a trailing LIMIT) using ``LIMIT (cap + 1)`` so any sub-list
    hitting its cap is explicitly recorded in ``truncated_sections``."""
    bound = dict(params or {})
    bound["_cap_plus"] = cap + 1
    rows = _fetch_dicts(pg, f"{sql} LIMIT %(_cap_plus)s", bound, withheld_out=withheld_out)
    if len(rows) > cap:
        _mark_truncated(truncated_sections, section)
        return rows[:cap], True
    return rows, False


def _is_undefined_table(exc: Exception) -> bool:
    return getattr(exc, "sqlstate", None) == "42P01"


def _pct(governed: str) -> str:
    """A governed condition inside a statement sent with %(name)s parameters."""
    return governed.replace("%", "%%")


def po_open_sql(include_pilot: bool) -> str:
    """The open purchase orders as ``open_purchase_orders`` counts them (BC pilot orders
    left out); ``include_pilot`` counts them in, flagged."""
    return _ms.counted_where("open_purchase_orders", {"bc_pilot": include_pilot})


def po_pilot_left_out_sql(table: str = "purchase_orders") -> str:
    """BC pilot purchase orders left out, in the words of the purchase-order measures' stated
    exclusion (``bc_pilot``), for a list that is not the open ones: read for the row of
    ``table`` (a PO's own lines, receipts and invoices carry its class and flag)."""
    pilot = next(p for p in _ms.parameters_of(_ms.measures()["open_purchase_orders"])
                 if p["id"] == "bc_pilot")
    text = _ms.on_alias(pilot["excludes_where"], "purchase_orders", table)
    return f"({text}) IS NOT TRUE"


def po_open_counted_as(include_pilot: bool, pilot_n: Any) -> dict[str, Any]:
    """``counted_as`` of a package's open purchase order count: the measure, its definition
    and the BC pilot orders with their count, flagged (counted in) or left out when
    include_pilot is false."""
    return _ms.counted_as("open_purchase_orders", {"po_count__bc_pilot": pilot_n}, "po_count",
                          on={"bc_pilot": include_pilot})


def party_open_orders_sql() -> str:
    """Per customer and currency: the open sales orders the measure ``open_orders`` counts
    (``AS open``, their value ``open_value``) and each bucket it leaves out
    (``open__<parameter>``), over the measure's own rows."""
    return (
        "SELECT customer_handle, value_currency, "
        + _pct(_ms.count_columns("open_orders", "open")) + ", "
        f"sum(value) FILTER (WHERE {_pct(_ms.where_sql('open_orders'))}) AS open_value "
        "FROM sales_orders "
        f"WHERE customer_handle = ANY(%(h)s) AND {_pct(_ms.base_where_sql('open_orders'))} "
        "GROUP BY customer_handle, value_currency"
    )


def party_open_pos_sql() -> str:
    """Per supplier and currency: the open purchase orders ``open_purchase_orders`` counts
    (``AS open``, their total ``open_value``, ``open_unpriced``: those with no total, which
    ``open_value`` leaves out) and the BC pilot orders among them or left out, as the measure
    says (``open__bc_pilot``), over the measure's own rows."""
    return (
        "SELECT supplier_handle, total_currency, "
        + _pct(_ms.count_columns("open_purchase_orders", "open")) + ", "
        f"sum(total) FILTER (WHERE {_pct(_ms.where_sql('open_purchase_orders'))}) AS open_value, "
        f"count(*) FILTER (WHERE total IS NULL AND {_pct(_ms.where_sql('open_purchase_orders'))}) "
        "AS open_unpriced "
        "FROM purchase_orders "
        f"WHERE supplier_handle = ANY(%(h)s) AND {_pct(_ms.base_where_sql('open_purchase_orders'))} "
        "GROUP BY supplier_handle, total_currency"
    )


def party_open_order_rows_sql() -> str:
    """The first ten open sales orders per customer, as ``open_orders`` counts them."""
    return (
        "SELECT customer_handle, order_number, customer_po, order_date, required_date, "
        "status, open_state, of_record, days_late, value, value_currency, handle, withheld "
        "FROM ("
        "  SELECT customer_handle, order_number, customer_po, order_date, required_date, "
        "         status, open_state, of_record, days_late, value, value_currency, handle, withheld, "
        "         ROW_NUMBER() OVER ("
        "             PARTITION BY customer_handle "
        "             ORDER BY required_date ASC NULLS LAST, order_date DESC NULLS LAST, handle"
        "         ) AS _rn "
        "  FROM sales_orders "
        f"  WHERE customer_handle = ANY(%(h)s) AND {_pct(_ms.where_sql('open_orders'))}"
        ") _so WHERE _rn <= 10 ORDER BY customer_handle, _rn"
    )


def _summarize_po_agg(
    agg_rows: Sequence[Mapping[str, Any]],
    *,
    include_pilot: bool,
) -> dict[str, Any]:
    """Compute exact unfiltered PO status counts and per-currency totals from a SQL
    ``GROUP BY status, pilot, currency`` result."""
    open_n = draft_n = closed_n = unknown_n = 0
    pilot_n = non_pilot_n = 0
    unpriced = {"pilot": 0, "non_pilot": 0}   # orders with no total: the sums leave them out
    all_totals: dict[str, Decimal] = defaultdict(Decimal)
    non_pilot_totals: dict[str, Decimal] = defaultdict(Decimal)
    pilot_totals: dict[str, Decimal] = defaultdict(Decimal)
    for r in agg_rows:
        n = int(r.get("n") or 0)
        st = str(r.get("status") or "").strip().lower()
        is_pilot = bool(r.get("pilot"))
        if st == "open":
            open_n += n
        elif st == "draft":
            draft_n += n
        elif st == "closed":
            closed_n += n
        else:
            unknown_n += n
        if is_pilot:
            pilot_n += n
        else:
            non_pilot_n += n
        unpriced["pilot" if is_pilot else "non_pilot"] += int(r.get("unpriced") or 0)
        raw_amt = r.get("total_amt")
        if raw_amt is not None and raw_amt != "":
            try:
                dec = Decimal(str(raw_amt))
            except Exception:  # noqa: BLE001
                dec = None
            if dec is not None:
                cur = str(r.get("currency") or "UNKNOWN")
                all_totals[cur] += dec
                if is_pilot:
                    pilot_totals[cur] += dec
                else:
                    non_pilot_totals[cur] += dec

    def _fmt(d: Mapping[str, Decimal]) -> dict[str, str]:
        return {k: format(v.quantize(Decimal("0.01")), "f") for k, v in sorted(d.items())}

    total_n = pilot_n + non_pilot_n
    return {
        "po_count": total_n if include_pilot else non_pilot_n,
        "non_pilot_po_count": non_pilot_n,
        "pilot_po_count": pilot_n,
        "status_counts": {
            "open": open_n,
            "draft": draft_n,
            "closed": closed_n,
            "unknown": unknown_n,
            "pilot": pilot_n,
            "non_pilot_total": non_pilot_n,
            "total": total_n,
        },
        "po_totals_by_currency": _fmt(all_totals if include_pilot else non_pilot_totals),
        "non_pilot_totals_by_currency": _fmt(non_pilot_totals),
        "pilot_totals_by_currency": _fmt(pilot_totals),
        "unpriced": {**unpriced, "po": unpriced["non_pilot"] + (unpriced["pilot"] if include_pilot else 0)},
    }


def _unpriced_count(rows: Sequence[Mapping[str, Any]]) -> int:
    """The orders among ``rows`` that state no total (NULL): a currency total over them leaves
    these out, so it is never given without this count."""
    return sum(1 for r in rows if r.get("total") is None)


def _draft_header(r: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "po_number": r.get("po_number"),
        "portal_po_number": r.get("portal_po_number"),
        "supplier_po_number": r.get("supplier_po_number"),
        "order_date": r.get("order_date"),
        "total": r.get("total"),
        "total_currency": r.get("total_currency"),
        "pilot": bool(r.get("pilot")),
        "handle": r.get("handle"),
    }


def _is_undefined_column(exc: Exception) -> bool:
    return getattr(exc, "sqlstate", None) == "42703"


def _fetch_dicts_fallback(
    pg: Any,
    primary_sql: str,
    fallback_sql: str,
    params: Any = None,
    *,
    withheld_out: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Run ``primary_sql`` and fall back to ``fallback_sql`` only on PostgreSQL
    ``UndefinedColumn`` (SQLSTATE 42703) so pre-27C schemas/fixtures still work."""
    if not hasattr(pg, "transaction"):
        return _fetch_dicts(pg, primary_sql, params, withheld_out=withheld_out)
    try:
        with pg.transaction():
            return _fetch_dicts(pg, primary_sql, params, withheld_out=withheld_out)
    except Exception as exc:
        if not _is_undefined_column(exc):
            raise
        with pg.transaction():
            return _fetch_dicts(pg, fallback_sql, params, withheld_out=withheld_out)


def _fetch_dicts_optional(
    pg: Any,
    sql: str,
    params: Any = None,
    *,
    withheld_out: set[str] | None = None,
) -> list[dict[str, Any]] | None:
    """Run an optional enrichment query inside a nested PG savepoint when ``pg.transaction``
    is available so a SQL error never aborts the outer ``REPEATABLE READ READ ONLY``
    transaction (SQLSTATE 25P02). Returns ``None`` on error."""
    try:
        if hasattr(pg, "transaction"):
            with pg.transaction():
                return _fetch_dicts(pg, sql, params, withheld_out=withheld_out)
        return _fetch_dicts(pg, sql, params, withheld_out=withheld_out)
    except Exception:  # noqa: BLE001 - optional enrichment; outer transaction stays clean
        return None


_FREE_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.ca", "hotmail.com", "hotmail.ca",
    "outlook.com", "live.com", "live.ca", "msn.com", "icloud.com", "me.com", "aol.com",
    "protonmail.com", "proton.me", "bell.net", "rogers.com", "sympatico.ca",
    "telus.net", "shaw.ca", "videotron.ca", "cogeco.ca", "comcast.net", "att.net",
})
_EMAIL_ADDR_RX = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _extract_party_contacts(
    pg: Any,
    table: str,
    profiles: Sequence[Mapping[str, Any]],
    ph_map: Mapping[str, Sequence[str]],
    internal_doms: Sequence[str],
) -> dict[str, dict[str, list[str]]]:
    """Map each party handle to its known direct email addresses and non-freemail party
    domains (from already-loaded ``profiles`` plus any sibling rows in ``table`` when
    ``party_handles`` spans multiple records)."""
    internal = {str(d).strip().lower() for d in internal_doms if d}
    emails_by_handle: dict[str, list[str]] = defaultdict(list)
    profile_handles: set[str] = set()
    for p in profiles:
        h = p.get("handle")
        if not h:
            continue
        profile_handles.add(str(h))
        raw_em = str(p.get("email") or "")
        if "@" in raw_em:
            emails_by_handle[str(h)].extend(_EMAIL_ADDR_RX.findall(raw_em.lower()))
    all_ph = sorted({h for hs in ph_map.values() for h in hs})
    extra_ph = [h for h in all_ph if h not in profile_handles]
    if extra_ph and table in ("customers", "suppliers"):
        sibs = _fetch_dicts_optional(
            pg,
            f"/* party_sibling_emails */ SELECT handle, email FROM {table} "
            "WHERE handle = ANY(%(h)s) AND email IS NOT NULL",
            {"h": extra_ph},
        )
        for r in sibs or ():
            sh = r.get("handle")
            raw_em = str(r.get("email") or "")
            if sh and "@" in raw_em:
                emails_by_handle[str(sh)].extend(_EMAIL_ADDR_RX.findall(raw_em.lower()))

    contacts: dict[str, dict[str, list[str]]] = {}
    for p in profiles:
        h = p.get("handle")
        if not h:
            continue
        group_hs = list(ph_map.get(str(h), [str(h)]))
        addrs: set[str] = set()
        doms: set[str] = set()
        for gh in group_hs:
            for addr in emails_by_handle.get(gh, ()):
                addr_l = addr.strip().lower()
                if "@" not in addr_l:
                    continue
                dom = addr_l.rsplit("@", 1)[1]
                if dom in internal:
                    continue
                addrs.add(addr_l)
                if dom not in _FREE_EMAIL_DOMAINS:
                    doms.add(dom)
        entry = {"addrs": sorted(addrs), "doms": sorted(doms)}
        for gh in group_hs:
            prev = contacts.get(gh)
            if prev is None:
                contacts[gh] = entry
            else:
                contacts[gh] = {
                    "addrs": sorted(set(prev["addrs"]) | addrs),
                    "doms": sorted(set(prev["doms"]) | doms),
                }
    return contacts


def _fmt_qty(val: Any) -> int | float:
    if val is None or val == "":
        return 0
    try:
        dec = Decimal(str(val))
    except Exception:  # noqa: BLE001
        return 0
    if dec == dec.to_integral_value():
        return int(dec)
    return float(dec.normalize())


def _enrich_po_rows(
    pg: Any,
    po_rows: Sequence[dict[str, Any]],
    *,
    fallback_lines: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """In-place batched enrichment for PO rows (zero N+1):
    1) Per-PO line receipt progress (``ordered_qty``, ``received_qty``, ``lines_open``,
       ``lines_total`` / ``receipt_progress``) from ``purchase_order_lines``.
    2) Cross-supplier PO-number collision flag (``same_po_number_other_suppliers`` /
       ``same_po_number_other_supplier_count``) from ``purchase_orders``.
    3) Ensures ``requested_date`` key is present on every PO row."""
    if not po_rows:
        return
    po_handles = sorted({str(r["handle"]) for r in po_rows if r.get("handle")})
    po_numbers = sorted({str(r["po_number"]).strip() for r in po_rows if r.get("po_number")})

    progress_by_h: dict[str, dict[str, Any]] = {}
    if po_handles:
        got_batch = False
        agg = _fetch_dicts_optional(
            pg,
            "/* po_line_progress */ SELECT po_handle, "
            "sum(coalesce(ordered_quantity, 0)) AS ordered_qty, "
            "sum(coalesce(received_quantity, 0)) AS received_qty, "
            "count(*) AS lines_total, "
            "count(*) FILTER ("
            "  WHERE coalesce(ordered_quantity, 0) > coalesce(received_quantity, 0)"
            ") AS lines_open "
            "FROM purchase_order_lines "
            "WHERE po_handle = ANY(%(h)s) "
            "GROUP BY po_handle",
            {"h": po_handles},
        )
        if agg is not None:
            if agg and "lines_total" in agg[0]:
                got_batch = True
                for r in agg:
                    ph = r.get("po_handle")
                    if not ph:
                        continue
                    progress_by_h[str(ph)] = {
                        "ordered_qty": _fmt_qty(r.get("ordered_qty")),
                        "received_qty": _fmt_qty(r.get("received_qty")),
                        "lines_open": int(r.get("lines_open") or 0),
                        "lines_total": int(r.get("lines_total") or 0),
                    }
            elif not agg:
                got_batch = True
        if not got_batch and fallback_lines:
            acc: dict[str, list[Any]] = {}
            for ln in fallback_lines:
                ph = ln.get("po_handle")
                if not ph:
                    continue
                bucket = acc.setdefault(str(ph), [Decimal(0), Decimal(0), 0, 0])
                oq = Decimal(str(ln.get("ordered_quantity") or 0))
                rq = Decimal(str(ln.get("received_quantity") or 0))
                bucket[0] += oq
                bucket[1] += rq
                bucket[2] += 1
                if oq > rq:
                    bucket[3] += 1
            for ph, (oq, rq, tot, opn) in acc.items():
                progress_by_h[ph] = {
                    "ordered_qty": _fmt_qty(oq),
                    "received_qty": _fmt_qty(rq),
                    "lines_open": opn,
                    "lines_total": tot,
                }

    collision_counts: dict[str, int] = {}
    if po_numbers:
        col_rows = _fetch_dicts_optional(
            pg,
            "/* po_number_collisions */ SELECT po_number, "
            "count(DISTINCT supplier_handle) AS supplier_count "
            "FROM purchase_orders "
            "WHERE po_number = ANY(%(nums)s) AND supplier_handle IS NOT NULL "
            "GROUP BY po_number "
            "HAVING count(DISTINCT supplier_handle) > 1",
            {"nums": po_numbers},
        )
        for r in col_rows or ():
            if "supplier_count" not in r:
                continue
            pn = str(r.get("po_number") or "").strip()
            cnt = int(r.get("supplier_count") or 0)
            if pn and cnt > 1:
                collision_counts[pn] = cnt - 1

    for po in po_rows:
        po.setdefault("requested_date", None)
        ph = str(po.get("handle") or "")
        if ph and ph in progress_by_h:
            prog = progress_by_h[ph]
            po["ordered_qty"] = prog["ordered_qty"]
            po["received_qty"] = prog["received_qty"]
            po["lines_open"] = prog["lines_open"]
            if "lines_total_currency" not in po:
                po["lines_total"] = prog["lines_total"]
            po["receipt_progress"] = dict(prog)
        pn = str(po.get("po_number") or "").strip()
        if pn and pn in collision_counts:
            po["same_po_number_other_suppliers"] = True
            po["same_po_number_other_supplier_count"] = collision_counts[pn]


def _fetch_capped_fallback(
    pg: Any,
    primary_sql: str,
    fallback_sql: str,
    params: Mapping[str, Any] | None,
    cap: int,
    *,
    section: str,
    truncated_sections: list[str],
    withheld_out: set[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """``_fetch_capped`` with ``UndefinedColumn`` (42703) fallback for pre-27C views."""
    if not hasattr(pg, "transaction"):
        return _fetch_capped(
            pg, primary_sql, params, cap,
            section=section, truncated_sections=truncated_sections, withheld_out=withheld_out,
        )
    try:
        with pg.transaction():
            return _fetch_capped(
                pg, primary_sql, params, cap,
                section=section, truncated_sections=truncated_sections, withheld_out=withheld_out,
            )
    except Exception as exc:
        if not _is_undefined_column(exc):
            raise
        with pg.transaction():
            return _fetch_capped(
                pg, fallback_sql, params, cap,
                section=section, truncated_sections=truncated_sections, withheld_out=withheld_out,
            )


def _apply_truncation(payload: dict[str, Any], truncated_sections: Sequence[str]) -> dict[str, Any]:
    secs = list(dict.fromkeys(truncated_sections))
    if secs:
        payload["truncated"] = True
        payload["truncated_sections"] = secs
        payload.setdefault(
            "truncation_note",
            "One or more sections hit a row bound (the tool's limit or the "
            f"{_SECTION_ROWS_GUARD:,}-row guard: " + ", ".join(secs)
            + "); narrow filters or use plx.sql for complete rows.",
        )
    else:
        payload.setdefault("truncated", False)
    return payload


def _group_party_totals(
    rows: Sequence[Mapping[str, Any]],
    party_key: str,
    cur_key: str,
    count_key: str = "order_count",
    total_key: str = "total_value",
) -> tuple[dict[str, int], dict[str, dict[str, str]]]:
    """Aggregate exact SQL ``GROUP BY <party>, <currency>`` rows into per-party exact
    counts and per-currency formatted totals (never summing across currencies)."""
    counts: dict[str, int] = defaultdict(int)
    sums: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for r in rows:
        h = r.get(party_key)
        if not h:
            continue
        counts[h] += int(r.get(count_key) or 0)
        raw = r.get(total_key)
        if raw is None or raw == "":
            continue
        try:
            dec = Decimal(str(raw))
        except Exception:  # noqa: BLE001
            continue
        cur = str(r.get(cur_key) or "UNKNOWN")
        sums[h][cur] += dec
    totals_out = {
        h: {c: format(v.quantize(Decimal("0.01")), "f") for c, v in sorted(curs.items())}
        for h, curs in sums.items()
    }
    return dict(counts), totals_out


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


def _mail_copies(pg: Any) -> str:
    """The reader's per-copy mail view on the session's guarded schema, by the name it is
    served under now (``comms_identity``): ``email_copies``; before ``sql_views follow`` made
    it, the one per-copy view under the table's own name."""
    row = pg.execute("SELECT to_regclass('email_copies') IS NULL "
                     "AND to_regclass('emails') IS NOT NULL").fetchone()
    return "emails" if row and row[0] is True else "email_copies"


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
            # by the copy's own handle (an attachment's parent is a mailbox copy)
            "SELECT handle, received_date, sender, subject, withheld "
            f"FROM {_mail_copies(pg)} WHERE handle = ANY(%(eh)s)",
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
    *, include_same_as: bool = True, limit: int | None = None,
    truncated_sections: list[str] | None = None,
    section: str = "linked_chain_records",
) -> list[dict[str, Any]]:
    """Fetch outgoing and incoming ``record_links`` in two separate indexed equality queries
    (``from_handle = ANY(...)`` and ``to_handle = ANY(...)`` — never an ``OR`` across two
    indexes on a security-barrier view)."""
    if not handles:
        return []
    limit = limit or _SECTION_ROWS_GUARD
    cond = (
        "(link_type = 'PurchaseOrder.same_record_as' OR from_type = ANY(%(ct)s) OR to_type = ANY(%(ct)s))"
        if include_same_as
        else "(from_type = ANY(%(ct)s) OR to_type = ANY(%(ct)s))"
    )
    out1 = _fetch_dicts(
        pg,
        f"SELECT from_handle, to_handle, link_type, from_type, to_type, tier, withheld "
        f"FROM record_links WHERE from_handle = ANY(%(h)s) AND {cond} ORDER BY to_handle, link_type LIMIT %(lim)s",
        {"h": handles, "ct": list(chain_types), "lim": limit + 1},
        withheld_out=withheld,
    )
    if len(out1) > limit:
        if truncated_sections is not None:
            _mark_truncated(truncated_sections, section)
        out1 = out1[:limit]
    out2 = _fetch_dicts(
        pg,
        f"SELECT from_handle, to_handle, link_type, from_type, to_type, tier, withheld "
        f"FROM record_links WHERE to_handle = ANY(%(h)s) AND {cond} ORDER BY from_handle, link_type LIMIT %(lim)s",
        {"h": handles, "ct": list(chain_types), "lim": limit + 1},
        withheld_out=withheld,
    )
    if len(out2) > limit:
        if truncated_sections is not None:
            _mark_truncated(truncated_sections, section)
        out2 = out2[:limit]
    return out1 + out2


def _internal_domains(pg: Any) -> list[str]:
    """Read internal company email domains dynamically from the reader's guarded ``staff``
    view (never hardcoded)."""
    rows = _fetch_dicts(
        pg,
        "SELECT DISTINCT lower(split_part(email, '@', 2)) AS dom "
        "FROM staff WHERE email LIKE '%@%'",
    )
    return sorted({str(r["dom"]).strip() for r in rows if r.get("dom")})


# 12-04 (owner: no limits on what the Ask can see): a package was trimmed to 44,000
# characters / 43,000 envelope bytes (its order and invoice lists emptied to fit) though its
# tools are Ask read tools (``ASK_RESULT_TOOLS``: 800,000 bytes, 400,000 characters shown)
_PACKAGE_BUDGET_CHARS = 380_000
# Hard ceiling on the post-firewall MCP double-serialized envelope
# (content[0].text + structuredContent + META_RESERVE_BYTES): headroom below
# ASK_RESULT_BYTES (800,000) for capture-label gaps so live package calls NEVER crash
# with result_too_large.
_PACKAGE_ENVELOPE_BUDGET_BYTES = 780_000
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
            if "counted_as" in path.split("."):
                return item   # the measure catalogue's own words (``measures.counted_as``)
            if key in _ALWAYS_ENVELOPE_KEYS:
                return {"untrusted_text": item[:ig.ENVELOPE_CHARS]}
            if key is not None and (
                ig._typed(key, item) or CONTRACT_TYPING.typed(key, item, path)
            ):
                return item
            if key in ("note", "contact_note", "overdue_basis", "basis", "truncation_note", "truncated_sections"):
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


def _envelope_budget_bytes(payload: Mapping[str, Any], tool_name: str) -> int:
    """Exact post-firewall MCP envelope size in UTF-8 bytes (double-serialized
    ``content[0].text`` + ``structuredContent`` + ``META_RESERVE_BYTES``), matching
    ``operating.mcp_server._envelope_bytes`` used by ``case_tools_host_labels._fits``."""
    from operating import mcp_server_results as msr
    fw = msr._firewall(payload, tool_name)
    text = json.dumps(fw, ensure_ascii=False, separators=(",", ":"))
    envelope = json.dumps(
        {"content": [{"type": "text", "text": text}], "structuredContent": fw, "isError": False},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return len(envelope) + msr.META_RESERVE_BYTES


def _fits_package_budget(
    payload: Mapping[str, Any],
    tool_name: str,
    max_chars: int,
    max_envelope_bytes: int | None,
) -> bool:
    from operating import mcp_server_results as msr
    fw = msr._firewall(payload, tool_name)
    text = json.dumps(fw, ensure_ascii=False, separators=(",", ":"))
    if len(text) > max_chars:
        return False
    if max_envelope_bytes is not None:
        envelope = json.dumps(
            {"content": [{"type": "text", "text": text}], "structuredContent": fw, "isError": False},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(envelope) + msr.META_RESERVE_BYTES > max_envelope_bytes:
            return False
    return True


_STRIPPABLE_ROW_FIELDS = (
    "description", "snippet", "subject", "verdict_reason", "status_reason",
    "receipt_note", "supplier_date_note", "copy_statuses", "body_preview",
)
# The section lists the size budget cuts, tier by tier: secondary noise before core detail
# before the primary headers (one of each primary header is kept while any tier is cut).
_BUDGET_TIERS: tuple[tuple[tuple[str, ...], ...], ...] = (
    (("freight_and_customs", "linked_chain_records"), ("po_events",), ("teams_messages",),
     ("attachments",), ("emails",), ("receipt_lines",), ("shipping_documents",),
     ("carrier_emails",), ("related_purchase_orders",), ("price_files", "email_attachments"),
     ("price_files", "sharepoint_files"), ("quotes",),
     ("freight_and_customs", "carrier_broker_ap_invoices"), ("freight_and_customs", "freight_bills"),
     ("freight_ap_invoices",), ("freight_bills",)),
    (("receipts",), ("supplier_invoices",), ("sales_invoices",), ("shipments",), ("lines",),
     ("sales_orders",), ("customer_pricing", "items"), ("reference_pricing", "items")),
    (("pilot_purchase_orders",), ("products",), ("customers",), ("suppliers",), ("purchase_orders",)),
)
_KEEP_ONE = frozenset({("purchase_orders",), ("customers",), ("suppliers",), ("products",)})


def _list_at(root: Any, path: tuple[str, ...]) -> list[Any] | None:
    for part in path:
        if not isinstance(root, dict) or part not in root:
            return None
        root = root[part]
    return root if isinstance(root, list) else None


def _fit_budget(
    payload: dict[str, Any],
    tool_name: str,
    *,
    max_chars: int = _PACKAGE_BUDGET_CHARS,
    max_envelope_bytes: int | None = None,
) -> dict[str, Any]:
    """Fit a package payload inside BOTH ``CLIENT_SHOWN_CHARS`` (what the client shows the
    model of one result) AND ``ASK_RESULT_BYTES`` (the post-firewall double-serialized MCP
    envelope) so live Ask calls never fail with ``result_too_large``. A payload that fits is
    returned whole. One that does not is cut by size, tier by tier (``_BUDGET_TIERS``), each
    tier to one row ceiling so its longest lists lose the most and each keeps its first rows
    in the order its SQL gave (newest or most relevant first); every cut section is named in
    ``truncated_sections`` with ``truncation_counts`` (shown of total) and the note says
    which sections hit a row bound instead and how to read the rest."""
    env_limit = (
        max_envelope_bytes
        if max_envelope_bytes is not None
        else (_PACKAGE_ENVELOPE_BUDGET_BYTES if max_chars == _PACKAGE_BUDGET_CHARS else None)
    )
    if _fits_package_budget(payload, tool_name, max_chars, env_limit):
        return payload

    out = json.loads(json.dumps(payload, ensure_ascii=False))
    bounded = list(out.get("truncated_sections") or [])  # hit a row bound when fetched
    totals: dict[tuple[str, ...], int] = {}  # each cut list's rows before the cut
    how: set[str] = set()

    # Pass 1: drop verbose nested sub-lists inside customer/supplier party cards first
    for group_key in ("customers", "suppliers"):
        cards = out.get(group_key)
        for r in cards if isinstance(cards, list) else ():
            if not isinstance(r, dict):
                continue
            bal = r.get("balances")
            if isinstance(bal, dict) and bal.get("top_overdue_invoices"):
                bal["top_overdue_invoices"] = []
                how.add("nested")
            for ok_key in ("open_sales_orders", "open_purchase_orders"):
                od = r.get(ok_key)
                if isinstance(od, dict) and od.get("orders"):
                    od["orders"] = []
                    how.add("nested")
            if r.get("recent_shipments"):
                r["recent_shipments"] = []
                how.add("nested")
            lc = r.get("last_contact")
            if isinstance(lc, dict):
                for ch in ("last_inbound_email", "last_outbound_email", "last_teams_message"):
                    m = lc.get(ch)
                    if isinstance(m, dict):
                        m.pop("snippet", None)
                        m.pop("received_at", None)
                        m.pop("created_at", None)

    def _label() -> None:
        """Say the cut as it stands: sections, rows shown of how many, how to read the rest."""
        counts = out.get("counts")
        if isinstance(counts, dict):
            for key in ("customers", "suppliers"):
                if isinstance(out.get(key), list) and f"{key}_returned" in counts:
                    counts[f"{key}_returned"] = len(out[key])
        summary_d = out.get("summary")
        if isinstance(out.get("purchase_orders"), list) and isinstance(summary_d, dict):
            true_po_n = summary_d.get("po_count")
            if isinstance(true_po_n, int) and len(out["purchase_orders"]) < true_po_n:
                out["po_rows_truncated"] = summary_d["po_rows_truncated"] = True
        cuts: dict[str, dict[str, int]] = {}
        for path, total in totals.items():
            shown = len(_list_at(out, path) or ())
            if shown < total:
                # the section's own name; a nested list that shares a name with another cut
                # section is told apart by its path
                name = path[0] if path[-1] == "items" else path[-1]
                cuts[".".join(map(str, path)) if name in cuts else name] = {
                    "shown": shown, "total": total}
        secs = list(bounded)
        for name in [*cuts, *(["nested_details"] if "nested" in how else []), "response_budget"]:
            _mark_truncated(secs, name)
        out.update(truncated=True, truncated_sections=secs)
        out.pop("truncation_counts", None)
        parts = []
        if cuts:
            out["truncation_counts"] = cuts
            parts.append("Cut to fit the result window, the first rows of each kept: " + "; ".join(
                f"{n} {c['shown']} of {'at least ' if n in bounded else ''}{c['total']} shown"
                for n, c in cuts.items()) + ".")
        if "nested" in how:
            parts.append("Per-party overdue invoice, order and shipment lists were emptied to fit; "
                         "ask about fewer parties to see them.")
        if "fields" in how:
            parts.append("Long text fields (descriptions, subjects, snippets) were dropped to fit.")
        if rest := [s for s in bounded if s not in cuts]:
            parts.append(f"Hit a row bound (the tool's limit or the {_SECTION_ROWS_GUARD:,}-row "
                         f"guard): {', '.join(rest)}.")
        out["truncation_note"] = " ".join([*parts, "Read the rest with plx.sql or narrow the filters."])

    def _fits() -> bool:
        _label()
        return _fits_package_budget(out, tool_name, max_chars, env_limit)

    def _ceiling(paths: Sequence[tuple[str, ...]], keep_one: bool) -> None:
        """Cut every list in ``paths`` to the largest common row ceiling that fits."""
        orig = {p: lst for p in paths if (lst := _list_at(out, p))}

        def cap(k: int) -> None:
            for p, lst in orig.items():
                keep = max(min(len(lst), k), 1 if keep_one and p in _KEEP_ONE else 0)
                if keep < len(lst):
                    totals.setdefault(p, len(lst))
                parent = out
                for part in p[:-1]:
                    parent = parent[part]
                parent[p[-1]] = lst[:keep]

        if not orig:
            return
        cap(0)
        if not _fits():
            return
        lo, hi, best = 1, max(len(v) for v in orig.values()) - 1, 0
        while lo <= hi:
            mid = (lo + hi) // 2
            cap(mid)
            if _fits():
                best, lo = mid, mid + 1
            else:
                hi = mid - 1
        cap(best)

    for tier in _BUDGET_TIERS:
        if _fits():
            break
        _ceiling(tier, keep_one=True)
    all_paths = [p for tier in _BUDGET_TIERS for p in tier]
    # Safety net so no payload can exceed the envelope bound: long text fields, then every
    # list down to none, then the summary's draft POs (top-level counts and totals are kept)
    if not _fits():
        for path in all_paths:
            for row in _list_at(out, path) or ():
                if isinstance(row, dict):
                    for field in _STRIPPABLE_ROW_FIELDS:
                        if row.pop(field, None) is not None:
                            how.add("fields")
            if _fits():
                break
    if not _fits():
        _ceiling(all_paths, keep_one=False)
    if not _fits() and isinstance(_list_at(out, ("summary", "draft_purchase_orders")), list):
        _ceiling([("summary", "draft_purchase_orders")], keep_one=False)
        out["summary"]["draft_purchase_orders_truncated"] = True
    _label()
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
        """``work(pg)`` in ONE REPEATABLE READ READ ONLY transaction as ``plx_sql_internal``
        (fixed statements: the guarded ``<biz>_sql`` views and raw links, ``raw``), with DOOR
        v2, RLS, people exclusion, column markings and comms reader settings enforced."""
        from operating.ontology_tools_sql import Door, reader_grant
        conn, scope = self._sql._reader(actor)
        door = Door(reader_grant(scope, full=self._sql._full(actor)))
        comms = self._sql._comms_settings(scope, actor)
        return self._sql._scoped(conn, door, work, extra=comms, raw=True)

    # ------------------------------------------------------------------ 1. purchase_order_package

    def _purchase_order_package(self, args: dict[str, Any], actor: Any) -> dict[str, Any]:
        po = _clean_str(args, "po", max_len=80)
        handle = _clean_str(args, "handle", max_len=512)
        supplier = _clean_str(args, "supplier", max_len=160)
        status = _clean_str(args, "status", max_len=20)
        raw_pilot = args.get("include_pilot")
        include_pilot = True if raw_pilot is None else bool(raw_pilot)
        limit = _clean_limit(args, default=25, maximum=50)
        if not any((po, handle, supplier)):
            raise _bad("provide at least one of po, handle, or supplier")
        if status and status not in ("open", "closed", "draft", "unknown", "all"):
            raise _bad("status must be open, closed, draft, unknown, or all")

        def work(pg: Any) -> dict[str, Any]:
            withheld: set[str] = set()
            truncated_sections: list[str] = []
            base_clauses: list[str] = []
            base_legacy_clauses: list[str] = []
            params: dict[str, Any] = {"lim": limit}
            if handle:
                base_clauses.append("handle = %(handle)s")
                base_legacy_clauses.append("handle = %(handle)s")
                params["handle"] = handle
            if po:
                params["spellings"] = _po_spellings(po)
                base_clauses.append(
                    "(po_number = ANY(%(spellings)s) OR portal_po_number = ANY(%(spellings)s) "
                    "OR supplier_po_number = ANY(%(spellings)s))"
                )
                base_legacy_clauses.append("(po_number = ANY(%(spellings)s) OR supplier_po_number = ANY(%(spellings)s))")
            if supplier:
                base_clauses.append("supplier ILIKE %(supplier)s")
                base_legacy_clauses.append("supplier ILIKE %(supplier)s")
                params["supplier"] = f"%{supplier}%"
            eff_status = status or ("all" if (po or handle) else "open")
            ident_clauses, ident_legacy = list(base_clauses), list(base_legacy_clauses)
            if eff_status != "all":
                base_clauses.append("status = %(status)s")
                base_legacy_clauses.append("status = %(status)s")
                params["status"] = eff_status
            # the rows listed: open ones as open_purchase_orders counts them (BC pilot orders
            # counted in, flagged, unless include_pilot is false), any other status with the
            # same pilot rule, the measures' stated exclusion
            if eff_status == "open":
                kept = [_pct(po_open_sql(include_pilot))]
            else:
                kept = (["status = %(status)s"] if eff_status != "all" else []) + (
                    [] if include_pilot else [po_pilot_left_out_sql()])
            clauses = [*ident_clauses, *kept]
            legacy_clauses = [*ident_legacy, *kept]
            base_where_sql = " WHERE " + " AND ".join(base_clauses) if base_clauses else ""
            base_legacy_where_sql = " WHERE " + " AND ".join(base_legacy_clauses) if base_legacy_clauses else ""
            where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
            legacy_where_sql = " WHERE " + " AND ".join(legacy_clauses) if legacy_clauses else ""
            order_sql = (
                "ORDER BY CASE status WHEN 'open' THEN 0 WHEN 'draft' THEN 1 ELSE 2 END, "
                "order_date DESC NULLS LAST, handle"
            )
            pos, _ = _fetch_capped_fallback(
                pg,
                "SELECT po_number, portal_po_number, supplier_po_number, supplier, vendor_number, order_date, "
                "requested_date, promised_date, status, status_reason, copy_statuses, "
                "receipt_note, supplier_date_note, verdict, verdict_reason, days_late, "
                "total, total_currency, lines_total, lines_total_currency, "
                f"purchaser, line_count, as_of, {_PILOT} AS pilot, supplier_handle, source_systems, "
                f"handle, withheld FROM purchase_orders{where_sql} {order_sql}",
                "SELECT po_number, supplier_po_number, supplier, vendor_number, order_date, "
                "requested_date, promised_date, status, status_reason, copy_statuses, "
                "receipt_note, supplier_date_note, verdict, verdict_reason, days_late, "
                "total, total_currency, lines_total, lines_total_currency, "
                f"purchaser, line_count, as_of, {_PILOT} AS pilot, supplier_handle, source_systems, "
                f"handle, withheld FROM purchase_orders{legacy_where_sql} {order_sql}",
                params,
                limit,
                section="purchase_orders",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )

            # Lightweight unfiltered aggregate over ALL matched POs (never distorted by LIMIT)
            unfiltered_agg: dict[str, Any] | None = None
            try:
                agg_rows = _fetch_dicts_fallback(
                    pg,
                    "SELECT lower(coalesce(status, '')) AS status, "
                    f"{_PILOT} AS pilot, "
                    "total_currency AS currency, "
                    "COUNT(*) AS n, SUM(total) AS total_amt, "
                    "COUNT(*) FILTER (WHERE total IS NULL) AS unpriced "
                    f"FROM purchase_orders{base_where_sql} "
                    "GROUP BY 1, 2, 3",
                    "SELECT lower(coalesce(status, '')) AS status, "
                    f"{_PILOT} AS pilot, "
                    "total_currency AS currency, "
                    "COUNT(*) AS n, SUM(total) AS total_amt, "
                    "COUNT(*) FILTER (WHERE total IS NULL) AS unpriced "
                    f"FROM purchase_orders{base_legacy_where_sql} "
                    "GROUP BY 1, 2, 3",
                    params,
                )
                if agg_rows and "n" in agg_rows[0]:
                    unfiltered_agg = _summarize_po_agg(agg_rows, include_pilot=include_pilot)
                elif not agg_rows and not pos:
                    unfiltered_agg = _summarize_po_agg([], include_pilot=include_pilot)
            except Exception:  # noqa: BLE001 - optional aggregate fallback on stub DBs
                unfiltered_agg = None

            def _fetch_all_drafts(extra_clause: str = "") -> list[dict[str, Any]]:
                d_clauses = [*base_clauses, "lower(coalesce(status, '')) = 'draft'"]
                d_legacy = [*base_legacy_clauses, "lower(coalesce(status, '')) = 'draft'"]
                if extra_clause:
                    d_clauses.append(extra_clause)
                    d_legacy.append(extra_clause)
                try:
                    rows = _fetch_dicts_fallback(
                        pg,
                        "SELECT po_number, portal_po_number, supplier_po_number, order_date, "
                        f"total, total_currency, {_PILOT} AS pilot, handle, withheld FROM purchase_orders "
                        f"WHERE {' AND '.join(d_clauses)} "
                        "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(_guard)s",
                        "SELECT po_number, supplier_po_number, order_date, "
                        f"total, total_currency, {_PILOT} AS pilot, handle, withheld FROM purchase_orders "
                        f"WHERE {' AND '.join(d_legacy)} "
                        "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(_guard)s",
                        {**params, "_guard": _SECTION_ROWS_GUARD + 1},
                        withheld_out=withheld,
                    )
                    if len(rows) > _SECTION_ROWS_GUARD:   # one past the guard: more exist
                        _mark_truncated(truncated_sections, "draft_purchase_orders")
                    return [_draft_header(r) for r in rows[:_SECTION_ROWS_GUARD]]
                except Exception:  # noqa: BLE001 - fallback cleanly on minimal stubs
                    return []

            if not pos:
                pilot_matches: list[dict[str, Any]] = []
                if not include_pilot:
                    p_clauses = [_PILOT, *base_clauses]
                    p_legacy = [_PILOT, *base_legacy_clauses]
                    try:
                        p_params = {**params, "pilot_lim": int(params["lim"]) + 1}
                        pilot_matches = _fetch_dicts_fallback(
                            pg,
                            "SELECT po_number, portal_po_number, supplier_po_number, supplier, order_date, "
                            "requested_date, status, verdict, days_late, total, total_currency, "
                            f"source_systems, {_PILOT} AS pilot, handle, withheld FROM purchase_orders "
                            f"WHERE {' AND '.join(p_clauses)} "
                            "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(pilot_lim)s",
                            "SELECT po_number, supplier_po_number, supplier, order_date, "
                            "requested_date, status, verdict, days_late, total, total_currency, "
                            f"source_systems, {_PILOT} AS pilot, handle, withheld FROM purchase_orders "
                            f"WHERE {' AND '.join(p_legacy)} "
                            "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(pilot_lim)s",
                            p_params,
                            withheld_out=withheld,
                        )
                    except Exception:  # noqa: BLE001 - optional breakdown on stub DBs
                        pilot_matches = []
                pilot_truncated = len(pilot_matches) > int(params["lim"])
                if pilot_truncated:
                    pilot_matches = pilot_matches[:int(params["lim"])]
                    _mark_truncated(truncated_sections, "pilot_purchase_orders")
                if unfiltered_agg is not None:
                    pilot_status_counts = unfiltered_agg["status_counts"]
                    true_pilot_n = unfiltered_agg["pilot_po_count"]
                    pilot_totals = unfiltered_agg["pilot_totals_by_currency"]
                    pilot_unpriced = unfiltered_agg["unpriced"]["pilot"]
                else:
                    pilot_status_counts = {
                        "open": sum(1 for r in pilot_matches if str(r.get("status") or "").lower() == "open"),
                        "draft": sum(1 for r in pilot_matches if str(r.get("status") or "").lower() == "draft"),
                        "closed": sum(1 for r in pilot_matches if str(r.get("status") or "").lower() == "closed"),
                        "unknown": sum(
                            1 for r in pilot_matches
                            if str(r.get("status") or "").lower() not in ("open", "draft", "closed")
                        ),
                        "pilot": len(pilot_matches),
                        "non_pilot_total": 0,
                        "total": len(pilot_matches),
                    }
                    true_pilot_n = len(pilot_matches)
                    pilot_totals = _sum_by_currency(pilot_matches, "total", "total_currency")
                    pilot_unpriced = _unpriced_count(pilot_matches)
                pilot_draft_pos = [
                    _draft_header(r)
                    for r in pilot_matches
                    if str(r.get("status") or "").lower() == "draft"
                ]
                if pilot_status_counts["draft"] > len(pilot_draft_pos):
                    fetched_drafts = _fetch_all_drafts(_PILOT if not include_pilot else "")
                    if fetched_drafts:
                        pilot_draft_pos = fetched_drafts
                return _apply_truncation({
                    "ok": True,
                    "query": {k: v for k, v in (("po", po), ("handle", handle), ("supplier", supplier), ("status", eff_status)) if v},
                    "po_count": 0,
                    "summary": {
                        "po_count": 0,
                        "non_pilot_po_count": 0,
                        "pilot_po_count": true_pilot_n,
                        "status_counts": pilot_status_counts,
                        **({"draft_purchase_orders": pilot_draft_pos} if pilot_draft_pos else {}),
                        **({"pilot_truncated": True} if pilot_truncated else {}),
                    },
                    "purchase_orders": [],
                    **({"pilot_purchase_orders": pilot_matches,
                        "pilot_po_count": true_pilot_n,
                        "pilot_truncated": pilot_truncated,
                        "pilot_totals_by_currency": pilot_totals,
                        "pilot_unpriced_count": pilot_unpriced}
                       if pilot_matches else {}),
                    "note": (
                        f"No non-pilot POs matched, but {true_pilot_n} BC-only (pilot=true) PO(s) matched "
                        "(listed in pilot_purchase_orders; omit include_pilot=false for full lines/receipts/invoices)."
                        if pilot_matches
                        else "No purchase orders visible to you matched this query."
                        + (" (BC pilot rows were excluded by include_pilot=false.)" if not include_pilot else "")
                    ),
                    "withheld_columns": sorted(withheld),
                    "partial": bool(withheld),
                }, truncated_sections)

            po_handles = [r["handle"] for r in pos if r.get("handle")]
            # Expand twin PO handles via PurchaseOrder.same_record_as (two indexed equality lookups)
            twin_rows = _fetch_record_links_for_handles(
                pg, po_handles, _CHAIN_TYPES, withheld, include_same_as=True,
                truncated_sections=truncated_sections,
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
                    pg, extra_twins, _CHAIN_TYPES, withheld, include_same_as=False,
                    truncated_sections=truncated_sections,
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
                for raw in (r.get("po_number"), r.get("portal_po_number"), r.get("supplier_po_number"))
                if raw
                for s in _po_spellings(str(raw))
            })
            digit_tokens = sorted({
                d
                for r in pos
                for raw in (r.get("po_number"), r.get("portal_po_number"), r.get("supplier_po_number"))
                if raw and (d := _po_digits(str(raw)))
            })
            word_re = _word_bounded_digit_regex(digit_tokens)

            # Scope bare po_number = ANY(%(n)s) joins by po_handle / supplier so cross-supplier
            # PO-number collisions never pollute another supplier's package.
            po_supplier_handles = sorted({str(r["supplier_handle"]) for r in pos if r.get("supplier_handle")})
            po_supplier_names = sorted({
                s for s in (
                    supplier,
                    *(str(r.get("supplier") or "").strip() for r in pos),
                )
                if s and len(s) >= 2
            })
            po_supplier_pats = [f"%{s}%" for s in po_supplier_names]
            sup_scope_parts: list[str] = []
            sup_scope_legacy_parts: list[str] = []
            sup_params: dict[str, Any] = {}
            if po_supplier_handles:
                sup_scope_parts.append("supplier_handle = ANY(%(sh)s)")
                sup_params["sh"] = po_supplier_handles
            if po_supplier_names:
                name_pred = (
                    "(supplier ILIKE ANY(%(spats)s) OR "
                    "(supplier IS NOT NULL AND length(btrim(supplier)) >= 3 AND EXISTS ("
                    "SELECT 1 FROM unnest(%(snames)s::text[]) AS _sn "
                    "WHERE position(lower(btrim(supplier)) in lower(_sn)) > 0)))"
                )
                sup_scope_parts.append(name_pred)
                sup_scope_legacy_parts.append(name_pred)
                sup_params["spats"] = po_supplier_pats
                sup_params["snames"] = po_supplier_names
            sup_scope_sql = "(" + " OR ".join(sup_scope_parts) + ")" if sup_scope_parts else ""
            sup_scope_legacy_sql = (
                "(" + " OR ".join(sup_scope_legacy_parts) + ")" if sup_scope_legacy_parts else ""
            )

            # 1. PO lines
            def pilot_clause(table: str) -> str:
                return f" AND {po_pilot_left_out_sql(table)}" if not include_pilot else ""
            pol_num_pred = (
                f"((po_number = ANY(%(n)s) OR portal_po_number = ANY(%(n)s)) AND {sup_scope_sql})"
                if sup_scope_sql
                else "(po_number = ANY(%(n)s) OR portal_po_number = ANY(%(n)s))"
            )
            pol_num_legacy = (
                f"(po_number = ANY(%(n)s) AND {sup_scope_legacy_sql})"
                if sup_scope_legacy_sql
                else "po_number = ANY(%(n)s)"
            )
            lines, _ = _fetch_capped_fallback(
                pg,
                "SELECT po_number, portal_po_number, supplier, item_code, description, ordered_quantity, "
                "received_quantity, invoiced_quantity, uom, unit_price, unit_price_currency, "
                "line_total, line_total_currency, expected_date, " + _rec_pilot("purchase_order_lines") + ", po_handle, handle, withheld "
                "FROM purchase_order_lines "
                f"WHERE (po_handle = ANY(%(h)s) OR {pol_num_pred})"
                + pilot_clause("purchase_order_lines")
                + " ORDER BY po_number, item_code",
                "SELECT po_number, supplier, item_code, description, ordered_quantity, "
                "received_quantity, invoiced_quantity, uom, unit_price, unit_price_currency, "
                "line_total, line_total_currency, expected_date, " + _rec_pilot("purchase_order_lines") + ", po_handle, handle, withheld "
                "FROM purchase_order_lines "
                f"WHERE (po_handle = ANY(%(h)s) OR {pol_num_legacy})"
                + pilot_clause("purchase_order_lines")
                + " ORDER BY po_number, item_code",
                {"h": all_handles_list, "n": exact_nums, **sup_params},
                _SECTION_ROWS_GUARD,
                section="lines",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )

            # 2. Receipts & receipt lines (lots)
            rec_num_pred = (
                f"(po_number = ANY(%(n)s) AND {sup_scope_sql})"
                if sup_scope_sql else "po_number = ANY(%(n)s)"
            )
            rec_num_legacy = (
                f"(po_number = ANY(%(n)s) AND {sup_scope_legacy_sql})"
                if sup_scope_legacy_sql else "po_number = ANY(%(n)s)"
            )
            receipts, _ = _fetch_capped_fallback(
                pg,
                "SELECT receipt_number, received_date, status, po_number, supplier, "
                "line_count, total_received_qty, " + _rec_pilot("receipts") + ", po_handle, handle, withheld "
                "FROM receipts "
                f"WHERE (po_handle = ANY(%(h)s) OR {rec_num_pred})"
                + pilot_clause("receipts")
                + " ORDER BY received_date DESC NULLS LAST",
                "SELECT receipt_number, received_date, status, po_number, supplier, "
                "line_count, total_received_qty, " + _rec_pilot("receipts") + ", po_handle, handle, withheld "
                "FROM receipts "
                f"WHERE (po_handle = ANY(%(h)s) OR {rec_num_legacy})"
                + pilot_clause("receipts")
                + " ORDER BY received_date DESC NULLS LAST",
                {"h": all_handles_list, "n": exact_nums, **sup_params},
                _SECTION_ROWS_GUARD,
                section="receipts",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )
            receipt_handles = [r["handle"] for r in receipts if r.get("handle")]
            rl_clauses = ["po_handle = ANY(%(h)s)"]
            if receipt_handles:
                rl_clauses.append("receipt_handle = ANY(%(rh)s)")
            if not supplier:
                rl_clauses.append("(po_handle IS NULL AND receipt_handle IS NULL AND po_number = ANY(%(n)s))")
            receipt_lines, _ = _fetch_capped(
                pg,
                "SELECT receipt_number, received_date, po_number, product, item_code, "
                "received_quantity, unit, unit_cost, unit_cost_currency, lot_number, "
                "lab_id, expiry_date, " + _rec_pilot("receipt_lines") + ", receipt_handle, lot_handle, handle, withheld "
                "FROM receipt_lines "
                f"WHERE ({' OR '.join(rl_clauses)})"
                + pilot_clause("receipt_lines")
                + " ORDER BY received_date DESC NULLS LAST",
                {"h": all_handles_list, "n": exact_nums, "rh": receipt_handles},
                _SECTION_ROWS_GUARD,
                section="receipt_lines",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )

            # 3. Supplier invoices (supplier-scoped po_number match + word-bounded description mention for carrier/broker bills)
            if sup_scope_sql:
                if supplier and not po and not handle:
                    inv_po_pred = f"(po_number = ANY(%(n)s) AND {sup_scope_sql})"
                    inv_po_legacy = (
                        f"(po_number = ANY(%(n)s) AND {sup_scope_legacy_sql})"
                        if sup_scope_legacy_sql else "po_number = ANY(%(n)s)"
                    )
                else:
                    inv_po_pred = f"(po_number = ANY(%(n)s) AND ({sup_scope_sql} OR payee_class = 'expense'))"
                    inv_po_legacy = (
                        f"(po_number = ANY(%(n)s) AND ({sup_scope_legacy_sql} OR payee_class = 'expense'))"
                        if sup_scope_legacy_sql else "po_number = ANY(%(n)s)"
                    )
            else:
                inv_po_pred = "po_number = ANY(%(n)s)"
                inv_po_legacy = "po_number = ANY(%(n)s)"
            inv_clauses = [inv_po_pred]
            inv_legacy_clauses = [inv_po_legacy]
            inv_params: dict[str, Any] = {"n": exact_nums, **sup_params}
            if word_re and len(pos) <= 5:
                inv_clauses.append("(description IS NOT NULL AND description ~* %(re)s)")
                inv_legacy_clauses.append("(description IS NOT NULL AND description ~* %(re)s)")
                inv_params["re"] = word_re
            invoices, _ = _fetch_capped_fallback(
                pg,
                "SELECT supplier, supplier_code, supplier_handle, document_number, document_type, document_date, "
                "due_date, original_amount, original_amount_currency, amount_due, "
                "amount_due_currency, paid, po_number, description, vendor_group, payee_class, "
                "" + _rec_pilot("supplier_invoices") + ", handle, withheld FROM supplier_invoices "
                f"WHERE ({' OR '.join(inv_clauses)})"
                + pilot_clause("supplier_invoices")
                + " ORDER BY document_date DESC NULLS LAST",
                "SELECT supplier, supplier_code, document_number, document_type, document_date, "
                "due_date, original_amount, original_amount_currency, amount_due, "
                "amount_due_currency, paid, po_number, description, vendor_group, payee_class, "
                "" + _rec_pilot("supplier_invoices") + ", handle, withheld FROM supplier_invoices "
                f"WHERE ({' OR '.join(inv_legacy_clauses)})"
                + pilot_clause("supplier_invoices")
                + " ORDER BY document_date DESC NULLS LAST",
                inv_params,
                _SECTION_ROWS_GUARD,
                section="supplier_invoices",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )
            po_suppliers_low = {str(r.get("supplier") or "").strip().lower() for r in pos if r.get("supplier")}
            po_supplier_handle_set = set(po_supplier_handles)
            supplier_bills: list[dict[str, Any]] = []
            freight_ap_bills: list[dict[str, Any]] = []
            for inv in invoices:
                _annotate_invoice_payment(inv)
                inv_sup = str(inv.get("supplier") or "").strip().lower()
                same_handle = bool(
                    po_supplier_handle_set
                    and inv.get("supplier_handle")
                    and str(inv["supplier_handle"]) in po_supplier_handle_set
                )
                same_name = bool(
                    po_suppliers_low
                    and inv_sup
                    and any(s in inv_sup or inv_sup in s for s in po_suppliers_low)
                )
                is_expense_or_other = (
                    inv.get("payee_class") == "expense"
                    or (not same_handle and po_suppliers_low and inv_sup and not same_name)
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
            freight_bills, _ = _fetch_capped(
                pg,
                "SELECT bill_number, tracking_number, carrier, shipper, consignee, status, "
                "bill_date, ship_date, eta, amount, amount_currency, po_reference, incoterm, "
                "po_handle, order_handle, source_systems, handle, withheld "
                f"FROM freight_bills WHERE {' OR '.join(fb_clauses)} "
                "ORDER BY bill_date DESC NULLS LAST",
                fb_params,
                _SECTION_ROWS_GUARD,
                section="freight_bills",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )

            # 5. Structured PO events from mail (OFFSET 0 prevents slow per-row pushdown into mail view)
            po_events: list[dict[str, Any]] = []
            has_ev = pg.execute("SELECT to_regclass('po_events') IS NOT NULL").fetchone()
            if has_ev and has_ev[0]:
                # an event names its PO by the handle it was read against: matched by
                # record, whatever version the PO's handle is now (``asked_join``)
                from operating.purchasing_events import asked_join
                po_events, _ = _fetch_capped(
                    pg,
                    "SELECT want.h AS po_handle, kind, event_date, eta_means, supplier_ref, "
                    "carrier, tracking, bol, invoice_number, amount, currency, quote, "
                    "attachment, attachment_handle, confidence, said_at, sender, subject, "
                    "handle, withheld FROM "
                    f"{asked_join('(SELECT * FROM po_events OFFSET 0)')} "
                    "ORDER BY said_at DESC NULLS LAST",
                    {"po": all_handles_list},
                    _SECTION_ROWS_GUARD,
                    section="po_events",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )

            # 6. ACL-filtered linked emails & Teams messages
            emails, _ = _fetch_capped(
                pg,
                "SELECT received_at, received_date, sender, subject, "
                f"left(said, {_MAX_SNIPPET}) AS snippet, attachments, handle, withheld "
                "FROM emails WHERE " + _links(pg, "h") + " AND NOT is_bulk "
                "ORDER BY received_at DESC",
                _with_keys({"h": all_handles_list}, "h"),
                _SECTION_ROWS_GUARD,
                section="emails",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )
            email_handles = [e["handle"] for e in emails if e.get("handle")]
            email_msg_refs = sorted({m for eh in email_handles if (m := _extract_msg_ref(eh))})

            teams, _ = _fetch_capped(
                pg,
                "SELECT created_at, created_date, author, chat_topic, "
                f"left(said, {_MAX_SNIPPET}) AS snippet, handle, withheld "
                "FROM teams_messages WHERE " + _links(pg, "h") + " "
                "ORDER BY created_at DESC",
                _with_keys({"h": all_handles_list}, "h"),
                _SECTION_ROWS_GUARD,
                section="teams_messages",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )

            # 7. Linked attachments (GIN records && and B-tree message_ref = ANY) + fast parent email lookup
            raw_atts, _ = _fetch_capped(
                pg,
                "SELECT name, extension, size, handle, withheld FROM attachments "
                "WHERE " + _links(pg, "h") + " ORDER BY handle",
                _with_keys({"h": all_handles_list}, "h"),
                _SECTION_ROWS_GUARD,
                section="attachments",
                truncated_sections=truncated_sections,
                withheld_out=withheld,
            )
            if email_msg_refs:
                seen_att_h = {a["handle"] for a in raw_atts if a.get("handle")}
                more_atts, _ = _fetch_capped(
                    pg,
                    "SELECT name, extension, size, handle, withheld FROM attachments "
                    "WHERE message_ref = ANY(%(mr)s) ORDER BY handle",
                    {"mr": email_msg_refs},
                    _SECTION_ROWS_GUARD,
                    section="attachments",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )
                for a in more_atts:
                    if a.get("handle") and a["handle"] not in seen_att_h:
                        seen_att_h.add(a["handle"])
                        raw_atts.append(a)
            attachments = _enrich_attachments_with_emails(pg, raw_atts, withheld)

            # Surface any matching BC-only (pilot=true) POs transparently when include_pilot=False
            pilot_extra: list[dict[str, Any]] = []
            if not include_pilot:
                p_clauses = [_PILOT]
                p_legacy = [_PILOT]
                if handle:
                    p_clauses.append("handle = %(handle)s")
                    p_legacy.append("handle = %(handle)s")
                if po:
                    p_clauses.append(
                        "(po_number = ANY(%(spellings)s) OR portal_po_number = ANY(%(spellings)s) "
                        "OR supplier_po_number = ANY(%(spellings)s))"
                    )
                    p_legacy.append("(po_number = ANY(%(spellings)s) OR supplier_po_number = ANY(%(spellings)s))")
                if supplier:
                    p_clauses.append("supplier ILIKE %(supplier)s")
                    p_legacy.append("supplier ILIKE %(supplier)s")
                if eff_status != "all":
                    p_clauses.append("status = %(status)s")
                    p_legacy.append("status = %(status)s")
                try:
                    pilot_extra = _fetch_dicts_fallback(
                        pg,
                        "SELECT po_number, portal_po_number, supplier_po_number, supplier, order_date, "
                        "requested_date, status, verdict, days_late, total, total_currency, "
                        f"source_systems, {_PILOT} AS pilot, handle, withheld FROM purchase_orders "
                        f"WHERE {' AND '.join(p_clauses)} "
                        "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(pilot_lim)s",
                        "SELECT po_number, supplier_po_number, supplier, order_date, "
                        "requested_date, status, verdict, days_late, total, total_currency, "
                        f"source_systems, {_PILOT} AS pilot, handle, withheld FROM purchase_orders "
                        f"WHERE {' AND '.join(p_legacy)} "
                        "ORDER BY order_date DESC NULLS LAST, handle LIMIT %(pilot_lim)s",
                        {**params, "pilot_lim": limit + 1},
                        withheld_out=withheld,
                    )
                except Exception:  # noqa: BLE001 - optional breakdown on stub DBs
                    pilot_extra = []
            pilot_truncated = len(pilot_extra) > limit  # the same list as purchase_orders: its limit
            if pilot_truncated:
                pilot_extra = pilot_extra[:limit]
                _mark_truncated(truncated_sections, "pilot_purchase_orders")

            paid_bill_n = sum(1 for b in supplier_bills if str(b.get("payment_status") or "").startswith("paid"))
            open_bill_n = sum(
                1 for b in supplier_bills
                if str(b.get("payment_status") or "").startswith("open")
                or str(b.get("payment_status") or "") == "unpaid"
            )
            as_of = next((r.get("as_of") for r in pos if r.get("as_of")), None)
            all_matched_pos = [*pos, *pilot_extra]
            _enrich_po_rows(pg, all_matched_pos, fallback_lines=lines)
            pilot_rows = [r for r in all_matched_pos if r.get("pilot") is True]
            non_pilot_rows = [r for r in all_matched_pos if r.get("pilot") is not True]
            pilot_breakout = (
                pilot_extra
                if not include_pilot
                else [
                    {
                        k: r.get(k)
                        for k in (
                            "po_number", "portal_po_number", "supplier_po_number", "supplier",
                            "order_date", "requested_date", "status", "verdict", "days_late",
                            "total", "total_currency", "source_systems", "pilot", "handle",
                            "ordered_qty", "received_qty", "lines_open", "receipt_progress",
                            "same_po_number_other_suppliers", "same_po_number_other_supplier_count",
                        )
                        if k in r or k in (
                            "po_number", "portal_po_number", "supplier_po_number", "supplier",
                            "order_date", "requested_date", "status", "verdict", "days_late",
                            "total", "total_currency", "source_systems", "pilot", "handle",
                        )
                    }
                    for r in pilot_rows
                ]
            )
            if unfiltered_agg is not None:
                status_counts = unfiltered_agg["status_counts"]
                true_po_count = unfiltered_agg["po_count"]
                true_non_pilot_count = unfiltered_agg["non_pilot_po_count"]
                true_pilot_count = unfiltered_agg["pilot_po_count"]
                po_totals_by_ccy = unfiltered_agg["po_totals_by_currency"]
                unpriced = unfiltered_agg["unpriced"]
                non_pilot_totals_by_ccy = unfiltered_agg["non_pilot_totals_by_currency"]
                pilot_totals_by_ccy = unfiltered_agg["pilot_totals_by_currency"]
            else:
                status_counts = {
                    "open": sum(1 for r in all_matched_pos if str(r.get("status") or "").lower() == "open"),
                    "draft": sum(1 for r in all_matched_pos if str(r.get("status") or "").lower() == "draft"),
                    "closed": sum(1 for r in all_matched_pos if str(r.get("status") or "").lower() == "closed"),
                    "unknown": sum(
                        1 for r in all_matched_pos
                        if str(r.get("status") or "").lower() not in ("open", "draft", "closed")
                    ),
                    "pilot": len(pilot_rows),
                    "non_pilot_total": len(non_pilot_rows),
                    "total": len(all_matched_pos),
                }
                true_po_count = len(pos)
                true_non_pilot_count = len(non_pilot_rows)
                true_pilot_count = len(pilot_rows)
                po_totals_by_ccy = _sum_by_currency(pos, "total", "total_currency")
                non_pilot_totals_by_ccy = _sum_by_currency(non_pilot_rows, "total", "total_currency")
                pilot_totals_by_ccy = _sum_by_currency(pilot_rows, "total", "total_currency")
                unpriced = {"po": _unpriced_count(pos), "non_pilot": _unpriced_count(non_pilot_rows),
                            "pilot": _unpriced_count(pilot_rows)}
            draft_pos = [
                _draft_header(r)
                for r in all_matched_pos
                if str(r.get("status") or "").lower() == "draft"
            ]
            if status_counts["draft"] > len(draft_pos):
                fetched_drafts = _fetch_all_drafts()
                if fetched_drafts:
                    draft_pos = fetched_drafts
            po_rows_truncated = len(pos) < true_po_count
            if po_rows_truncated:
                _mark_truncated(truncated_sections, "purchase_orders")
            has_pilot_any = true_pilot_count > 0 or bool(pilot_rows)
            summary = {
                "po_count": true_po_count,
                **({"counted_as": {"po_count": po_open_counted_as(
                    include_pilot, true_pilot_count)}} if eff_status == "open" else {}),
                "non_pilot_po_count": true_non_pilot_count,
                "pilot_po_count": true_pilot_count,
                "status_counts": status_counts,
                **({"draft_purchase_orders": draft_pos} if draft_pos else {}),
                **({"po_rows_truncated": True} if po_rows_truncated else {}),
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
                "po_totals_by_currency": po_totals_by_ccy,
                "po_unpriced_count": unpriced["po"],
                **({"non_pilot_totals_by_currency": non_pilot_totals_by_ccy,
                    "non_pilot_unpriced_count": unpriced["non_pilot"]}
                   if has_pilot_any else {}),
                **({"pilot_totals_by_currency": pilot_totals_by_ccy,
                    "pilot_unpriced_count": unpriced["pilot"]}
                   if has_pilot_any else {}),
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
            return _apply_truncation({
                "ok": True,
                "as_of": as_of,
                "summary": summary,
                "purchase_orders": pos,
                **({"po_rows_truncated": True} if po_rows_truncated else {}),
                **({"pilot_purchase_orders": pilot_breakout} if pilot_breakout else {}),
                "lines": lines,
                "receipts": receipts,
                "receipt_lines": receipt_lines,
                "supplier_invoices": supplier_bills,
                "freight_and_customs": {
                    "freight_bills": freight_bills,
                    "carrier_broker_ap_invoices": freight_ap_bills,
                    "linked_chain_records": linked_chain,
                },
                "po_events": po_events,
                "emails": emails,
                "teams_messages": teams,
                "attachments": attachments,
                "withheld_columns": sorted(withheld),
                "partial": bool(withheld),
            }, truncated_sections)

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
            truncated_sections: list[str] = []
            internal_doms = _internal_domains(pg) if include_contact else []
            out_customers: list[dict[str, Any]] = []
            out_suppliers: list[dict[str, Any]] = []
            total_overdue_customers: int | None = None
            total_overdue_suppliers: int | None = None

            if want_customers:
                cust_profiles, total_overdue_customers = self._load_customers(
                    pg, parties=parties, overdue_only=overdue_customers,
                    min_days=min_days_eff, limit=limit, withheld=withheld,
                    truncated_sections=truncated_sections,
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
                    truncated_sections=truncated_sections,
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
            return _apply_truncation(res, truncated_sections)

        return _finalize_package(self._run_scoped(actor, work), PARTY_BRIEF)

    def _load_customers(
        self, pg: Any, *, parties: Sequence[str], overdue_only: bool,
        min_days: int, limit: int, withheld: set[str],
        truncated_sections: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        total_overdue: int | None = None
        secs = truncated_sections if truncated_sections is not None else []
        if overdue_only and not parties:
            cnt = pg.execute(
                "SELECT count(DISTINCT customer_handle) FROM customer_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int",
                {"d": min_days},
            ).fetchone()
            total_overdue = int(cnt[0] or 0) if cnt else 0
            ranked, _ = _fetch_capped(
                pg,
                "SELECT customer_handle, max(customer) AS customer, "
                "sum(amount_due) AS sort_amt, min(due_date) AS oldest_due "
                "FROM customer_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int "
                "GROUP BY customer_handle "
                "ORDER BY sort_amt DESC NULLS LAST, oldest_due ASC NULLS LAST",
                {"d": min_days},
                limit,
                section="customers",
                truncated_sections=secs,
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
        profs, _ = _fetch_capped(
            pg,
            "SELECT name, customer_code, chain, currency, email, phone, contact_person, "
            "salesperson, credit_limit, credit_limit_currency, blocked, party_handles, "
            "source_systems, handle, withheld FROM customers "
            "WHERE handle = ANY(%(ex)s) OR " + _copies.one_of_any("customer_code", "%(ex)s") + " "
            "OR name ILIKE ANY(%(pats)s) OR chain ILIKE ANY(%(pats)s) "
            "ORDER BY name",
            {"ex": exact, "pats": pats},
            limit,
            section="customers",
            truncated_sections=secs,
            withheld_out=withheld,
        )
        return profs, total_overdue

    def _load_suppliers(
        self, pg: Any, *, parties: Sequence[str], overdue_only: bool,
        min_days: int, limit: int, withheld: set[str],
        truncated_sections: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        total_overdue: int | None = None
        secs = truncated_sections if truncated_sections is not None else []
        if overdue_only and not parties:
            cnt = pg.execute(
                "SELECT count(DISTINCT supplier_handle) FROM supplier_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int",
                {"d": min_days},
            ).fetchone()
            total_overdue = int(cnt[0] or 0) if cnt else 0
            ranked, _ = _fetch_capped(
                pg,
                "SELECT supplier_handle, max(supplier) AS supplier, "
                "sum(amount_due) AS sort_amt, min(due_date) AS oldest_due "
                "FROM supplier_balances "
                "WHERE amount_due > 0 AND due_date <= current_date - %(d)s::int "
                "GROUP BY supplier_handle "
                "ORDER BY sort_amt DESC NULLS LAST, oldest_due ASC NULLS LAST",
                {"d": min_days},
                limit,
                section="suppliers",
                truncated_sections=secs,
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
        profs, _ = _fetch_capped(
            pg,
            "SELECT name, supplier_code, currency, status, blocked, supplier_type, "
            "incoterms, lead_time_days, email, phone, party_handles, source_systems, "
            "handle, withheld FROM suppliers "
            "WHERE handle = ANY(%(ex)s) OR " + _copies.one_of_any("supplier_code", "%(ex)s") + " "
            "OR name ILIKE ANY(%(pats)s) "
            "ORDER BY name",
            {"ex": exact, "pats": pats},
            limit,
            section="suppliers",
            truncated_sections=secs,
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

        # Open sales orders as the measure open_orders counts them (its own rows), and each
        # bucket it leaves out counted beside: exact per-customer counts and currency totals
        # via SQL GROUP BY (never a shared LIMIT)
        order_agg = _fetch_dicts(pg, party_open_orders_sql(), {"h": handles})
        live_counts_by_c: dict[str, int] = defaultdict(int)
        left_out_by_c: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        live_sums_by_c: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
        for r in order_agg:
            ch = r.get("customer_handle")
            if not ch:
                continue
            cur = str(r.get("value_currency") or "UNKNOWN")
            live_counts_by_c[ch] += int(r.get("open") or 0)
            for col, n in r.items():
                if col.startswith("open__"):
                    left_out_by_c[ch][col] += int(n or 0)
            raw_val = r.get("open_value")
            if raw_val is None or raw_val == "":
                continue
            try:
                live_sums_by_c[ch][cur] += Decimal(str(raw_val))
            except Exception:  # noqa: BLE001
                continue
        order_totals_by_c = {
            h: {c: format(v.quantize(Decimal("0.01")), "f") for c, v in sorted(curs.items())}
            for h, curs in live_sums_by_c.items()
        }
        # 2) Top-10 counted rows per customer via ROW_NUMBER() OVER (PARTITION BY customer_handle)
        orders = _fetch_dicts(pg, party_open_order_rows_sql(), {"h": handles},
                              withheld_out=withheld)
        orders_by_c: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for o in orders:
            orders_by_c[o["customer_handle"]].append(o)

        # Recent shipments: top-5 per customer via ROW_NUMBER() OVER (PARTITION BY customer_handle)
        ships = _fetch_dicts(
            pg,
            "SELECT customer_handle, shipment_number, ship_date, order_number, required_date, "
            "on_time, days_late AS shipment_days_late, carrier, status, pilot, handle, withheld "
            "FROM ("
            "  SELECT customer_handle, shipment_number, ship_date, order_number, required_date, "
            "         on_time, days_late, carrier, status, " + _rec_pilot("shipments") + ", handle, withheld, "
            "         ROW_NUMBER() OVER ("
            "             PARTITION BY customer_handle "
            "             ORDER BY ship_date DESC NULLS LAST, handle"
            "         ) AS _rn "
            "  FROM shipments WHERE customer_handle = ANY(%(h)s)"
            ") _sh WHERE _rn <= 5 ORDER BY customer_handle, _rn",
            {"h": handles},
            withheld_out=withheld,
        )
        ships_by_c: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in ships:
            if "days_late" in s and "shipment_days_late" not in s:
                s["shipment_days_late"] = s.pop("days_late")
            ships_by_c[s["customer_handle"]].append(s)

        # Batched pre-tax invoiced sales summary (YTD + last 6 months by YYYY-MM & currency)
        # (every document_kind: sales net of Sage credit notes, as the revenue measure is)
        invoiced_by_c: dict[str, dict[str, Any]] = {}
        inv_rows = _fetch_dicts_optional(
            pg,
            "/* party_invoiced_sales */ SELECT customer_handle, "
            "to_char(date_trunc('month', invoice_date), 'YYYY-MM') AS ym, "
            "coalesce(subtotal_currency, 'UNKNOWN') AS ccy, "
            "sum(subtotal) AS subtotal_sum, "
            "bool_or(invoice_date >= date_trunc('year', current_date)::date) AS is_ytd, "
            "bool_or(invoice_date >= (date_trunc('month', current_date) - interval '5 months')::date) AS is_recent_6m "
            "FROM sales_invoices "
            "WHERE customer_handle = ANY(%(h)s) "
            "  AND invoice_date IS NOT NULL "
            "  AND coalesce(to_jsonb(sales_invoices) ->> 'is_test', 'false') <> 'true' "
            "  AND invoice_date >= least("
            "        date_trunc('year', current_date)::date, "
            "        (date_trunc('month', current_date) - interval '5 months')::date"
            "      ) "
            "GROUP BY 1, 2, 3 "
            "ORDER BY customer_handle, ym DESC, ccy",
            {"h": handles},
        )
        if inv_rows is not None:
            ytd_acc: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
            mon_acc: dict[str, dict[str, dict[str, Decimal]]] = defaultdict(
                lambda: defaultdict(lambda: defaultdict(Decimal))
            )
            for r in inv_rows:
                ch = r.get("customer_handle")
                ccy = str(r.get("ccy") or "UNKNOWN")
                ym = str(r.get("ym") or "")
                raw_sub = r.get("subtotal_sum")
                if not ch or raw_sub is None or raw_sub == "":
                    continue
                try:
                    dec = Decimal(str(raw_sub))
                except Exception:  # noqa: BLE001
                    continue
                if r.get("is_ytd"):
                    ytd_acc[str(ch)][ccy] += dec
                if r.get("is_recent_6m") and ym:
                    mon_acc[str(ch)][ym][ccy] += dec
            for ch in handles:
                ytd_fmt = {
                    c: format(v.quantize(Decimal("0.01")), "f")
                    for c, v in sorted(ytd_acc.get(ch, {}).items())
                }
                months_sorted = sorted(mon_acc.get(ch, {}).keys(), reverse=True)[:6]
                mon_fmt = {
                    ym: {
                        c: format(v.quantize(Decimal("0.01")), "f")
                        for c, v in sorted(mon_acc[ch][ym].items())
                    }
                    for ym in months_sorted
                }
                invoiced_by_c[ch] = {
                    "ytd_subtotal_by_currency": ytd_fmt,
                    "recent_months_subtotal": mon_fmt,
                }

        # Last contact (inbound email, outbound email, Teams) via single GIN-indexed batch
        party_contacts = (
            _extract_party_contacts(pg, "customers", profiles, ph_map, internal_doms)
            if include_contact and all_ph else {}
        )
        last_in, last_out, last_teams = (
            self._batch_last_contact(
                pg, "customers", all_ph, internal_doms, withheld,
                party_contacts=party_contacts,
            )
            if include_contact and all_ph else ({}, {}, {})
        )

        out: list[dict[str, Any]] = []
        for p in profiles:
            h = p["handle"]
            cb = bals_by_c.get(h, [])
            overdue_docs = [b for b in cb if int(b.get("live_days_overdue") or 0) > 0]
            oldest_due = min((b["due_date"] for b in overdue_docs if b.get("due_date")), default=None)
            max_overdue = max((int(b["live_days_overdue"]) for b in overdue_docs), default=0)
            sample_orders = orders_by_c.get(h, [])[:10]
            live_order_count = live_counts_by_c.get(h, 0)
            exact_order_totals = order_totals_by_c.get(h, {})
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
                    "count": live_order_count,
                    "counted_as": {"count": _ms.counted_as("open_orders", {
                        **{f"open__{p['id']}": 0 for p, _w in (
                            *_ms.left_out_sql("open_orders"), *_ms.flagged_sql("open_orders"))},
                        **left_out_by_c.get(h, {})}, "open")},
                    "total_by_currency": exact_order_totals,
                    "orders": sample_orders,
                    **({"orders_truncated": True} if live_order_count > len(sample_orders) else {}),
                },
                "recent_shipments": ships_by_c.get(h, [])[:5],
                **({"invoiced_sales": invoiced_by_c[h]} if h in invoiced_by_c else {}),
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

        # Open purchase orders as open_purchase_orders counts them, the BC pilot orders
        # (flagged or left out, as the measure says) counted beside:
        # 1) Exact per-supplier counts and currency totals via SQL GROUP BY (never a shared LIMIT!)
        po_agg = _fetch_dicts(pg, party_open_pos_sql(), {"h": handles})
        po_counts_by_s, po_totals_by_s = _group_party_totals(
            po_agg, "supplier_handle", "total_currency", count_key="open", total_key="open_value"
        )
        po_left_out_by_s: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        po_unpriced_by_s: dict[str, int] = defaultdict(int)
        for r in po_agg:
            if r.get("supplier_handle"):
                po_unpriced_by_s[r["supplier_handle"]] += int(r.get("open_unpriced") or 0)
                for col, n in r.items():
                    if col.startswith("open__"):
                        po_left_out_by_s[r["supplier_handle"]][col] += int(n or 0)
        # 2) Top-10 sample rows per supplier via ROW_NUMBER() OVER (PARTITION BY supplier_handle):
        #    the measure's rows (a BC pilot order is left out of them, as of its count)
        pos = _fetch_dicts_fallback(
            pg,
            "SELECT supplier_handle, po_number, portal_po_number, supplier_po_number, order_date, requested_date, "
            "promised_date, status, verdict, days_late, total, total_currency, pilot, handle, withheld "
            "FROM ("
            "  SELECT supplier_handle, po_number, portal_po_number, supplier_po_number, order_date, requested_date, "
            f"         promised_date, status, verdict, days_late, total, total_currency, {_PILOT} AS pilot, handle, withheld, "
            "         ROW_NUMBER() OVER ("
            "             PARTITION BY supplier_handle "
            "             ORDER BY order_date DESC NULLS LAST, handle"
            "         ) AS _rn "
            "  FROM purchase_orders "
            f"  WHERE supplier_handle = ANY(%(h)s) AND {_pct(_ms.where_sql('open_purchase_orders'))}"
            ") _po WHERE _rn <= 10 ORDER BY supplier_handle, _rn",
            "SELECT supplier_handle, po_number, supplier_po_number, order_date, requested_date, "
            "promised_date, status, verdict, days_late, total, total_currency, pilot, handle, withheld "
            "FROM ("
            "  SELECT supplier_handle, po_number, supplier_po_number, order_date, requested_date, "
            f"         promised_date, status, verdict, days_late, total, total_currency, {_PILOT} AS pilot, handle, withheld, "
            "         ROW_NUMBER() OVER ("
            "             PARTITION BY supplier_handle "
            "             ORDER BY order_date DESC NULLS LAST, handle"
            "         ) AS _rn "
            "  FROM purchase_orders "
            f"  WHERE supplier_handle = ANY(%(h)s) AND {_pct(_ms.where_sql('open_purchase_orders'))}"
            ") _po WHERE _rn <= 10 ORDER BY supplier_handle, _rn",
            {"h": handles},
            withheld_out=withheld,
        )
        _enrich_po_rows(pg, pos)
        pos_by_s: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for o in pos:
            pos_by_s[o["supplier_handle"]].append(o)

        party_contacts = (
            _extract_party_contacts(pg, "suppliers", profiles, ph_map, internal_doms)
            if include_contact and all_ph else {}
        )
        last_in, last_out, last_teams = (
            self._batch_last_contact(
                pg, "suppliers", all_ph, internal_doms, withheld,
                party_contacts=party_contacts,
            )
            if include_contact and all_ph else ({}, {}, {})
        )

        out: list[dict[str, Any]] = []
        for p in profiles:
            h = p["handle"]
            sb = bals_by_s.get(h, [])
            overdue_docs = [b for b in sb if int(b.get("live_days_overdue") or 0) > 0]
            oldest_due = min((b["due_date"] for b in overdue_docs if b.get("due_date")), default=None)
            max_overdue = max((int(b["live_days_overdue"]) for b in overdue_docs), default=0)
            sample_pos = pos_by_s.get(h, [])[:10]
            exact_po_count = po_counts_by_s.get(h, 0)
            exact_po_totals = po_totals_by_s.get(h, {})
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
                    "count": exact_po_count,
                    "counted_as": {"count": _ms.counted_as("open_purchase_orders", {
                        **{f"open__{q['id']}": 0 for q, _w in (
                            *_ms.left_out_sql("open_purchase_orders"),
                            *_ms.flagged_sql("open_purchase_orders"))},
                        **po_left_out_by_s.get(h, {})}, "open")},
                    "total_by_currency": exact_po_totals,
                    "unpriced_count": po_unpriced_by_s.get(h, 0),
                    "orders": sample_pos,
                    **({"orders_truncated": True} if exact_po_count > len(sample_pos) else {}),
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
        *,
        party_contacts: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """Single GIN-indexed pass over guarded ``emails`` and ``teams_messages`` returning
        the latest inbound email, latest outbound email, and latest Teams message per party
        handle (100% ACL-filtered). Prefers direct-contact emails where the party's known
        email address/domain appears in ``e.addresses`` / ``e.domains`` over incidental body
        mentions (falling back to mention-only tagged ``match_basis: 'mention_only'``)."""
        assert array_col in ("customers", "suppliers")
        contacts_payload = json.dumps({
            ph: {
                "addrs": list((party_contacts or {}).get(ph, {}).get("addrs") or ()),
                "doms": list((party_contacts or {}).get(ph, {}).get("doms") or ()),
            }
            for ph in party_handles
        })
        primary_mail_sql = (
            f"WITH party_contacts AS ("
            f"  SELECT k AS ph, "
            f"         ARRAY(SELECT jsonb_array_elements_text(coalesce(v->'addrs', '[]'::jsonb))) AS addrs, "
            f"         ARRAY(SELECT jsonb_array_elements_text(coalesce(v->'doms', '[]'::jsonb))) AS doms "
            f"  FROM jsonb_each(%(contacts)s::jsonb) AS kv(k, v)"
            f"), matched AS ("
            f"  SELECT u.ph, e.received_at, e.received_date, e.sender, "
            f"         e.sender_domain, e.subject, e.handle, e.withheld, "
            f"         (lower(coalesce(e.sender_domain, '')) = ANY(%(doms)s)) AS is_outbound, "
            f"         ("
            f"           coalesce(e.addresses, ARRAY[]::text[]) && coalesce(pc.addrs, ARRAY[]::text[]) "
            f"           OR coalesce(e.domains, ARRAY[]::text[]) && coalesce(pc.doms, ARRAY[]::text[])"
            f"         ) AS is_direct "
            f"  FROM emails e "
            f"  CROSS JOIN LATERAL unnest(e.{array_col}) AS u(ph) "
            f"  LEFT JOIN party_contacts pc ON pc.ph = u.ph "
            f"  WHERE e.{array_col} && %(ph)s::text[] AND NOT e.is_bulk "
            f"    AND u.ph = ANY(%(ph)s::text[])"
            f") "
            f"SELECT DISTINCT ON (ph, is_outbound) "
            f"  ph, is_outbound, is_direct, received_at, received_date, sender, subject, handle, withheld "
            f"FROM matched "
            f"ORDER BY ph, is_outbound, is_direct DESC, received_at DESC"
        )
        legacy_mail_sql = (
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
            f"ORDER BY ph, is_outbound, received_at DESC"
        )
        mail_rows = _fetch_dicts_fallback(
            pg,
            primary_mail_sql,
            legacy_mail_sql,
            {"ph": party_handles, "doms": internal_doms, "contacts": contacts_payload},
            withheld_out=withheld,
        )
        has_contact = {
            ph: bool(
                (party_contacts or {}).get(ph, {}).get("addrs")
                or (party_contacts or {}).get(ph, {}).get("doms")
            )
            for ph in party_handles
        }
        last_in: dict[str, dict[str, Any]] = {}
        last_out: dict[str, dict[str, Any]] = {}
        for r in mail_rows:
            ph = r.pop("ph")
            is_out = bool(r.pop("is_outbound"))
            is_direct = r.pop("is_direct", None)
            r["direction"] = "outbound" if is_out else "inbound"
            if is_direct is True:
                r["match_basis"] = "direct_contact"
            elif is_direct is False and has_contact.get(ph, False):
                r["match_basis"] = "mention_only"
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
            if not cands:
                return None
            direct = [c for c in cands if c.get("match_basis") != "mention_only"]
            pool = direct or cands
            return max(pool, key=lambda r: str(r.get(ts_key) or ""))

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
            truncated_sections: list[str] = []
            po_spellings = _po_spellings(po) if po else []
            po_digits = [_po_digits(po)] if po and _po_digits(po) else []
            po_re = _word_bounded_digit_regex(po_digits) if po_digits else None
            cust_filter = customer or party
            shipper_filter = shipper or party
            party_names = [x for x in dict.fromkeys((party, shipper, customer)) if x]

            # 0. Resolve order -> sales_orders (handle, customer_handle, customer_po) when order is provided
            resolved_orders: list[dict[str, Any]] = []
            resolved_order_handles: list[str] = []
            resolved_order_cust_handles: list[str] = []
            resolved_order_cpos: list[str] = []
            if order:
                # min(limit, 25) kept: it resolves which orders ``order`` means; their handles choose
                # the shipments, bills and mail below, so a wider match changes those rows' meaning
                try:
                    so_sql = (
                        "SELECT order_number, customer, customer_code, customer_po, status, "
                        "open_state, order_date, required_date, value, value_currency, "
                        "customer_handle, handle, withheld "
                        "FROM sales_orders "
                        "WHERE order_number ILIKE %(ord)s OR customer_po ILIKE %(ord)s "
                        "ORDER BY order_date DESC NULLS LAST, handle"
                    )
                    if hasattr(pg, "transaction"):
                        with pg.transaction():
                            resolved_orders, _ = _fetch_capped(
                                pg, so_sql, {"ord": f"%{order}%"}, min(limit, 25),
                                section="sales_orders",
                                truncated_sections=truncated_sections,
                                withheld_out=withheld,
                            )
                    else:
                        resolved_orders, _ = _fetch_capped(
                            pg, so_sql, {"ord": f"%{order}%"}, min(limit, 25),
                            section="sales_orders",
                            truncated_sections=truncated_sections,
                            withheld_out=withheld,
                        )
                except Exception as exc:  # noqa: BLE001 - optional enrichment on minimal fixtures
                    if _is_undefined_table(exc) or _is_undefined_column(exc):
                        resolved_orders = []
                    else:
                        raise
                resolved_order_handles = sorted({
                    str(r["handle"]) for r in resolved_orders if r.get("handle")
                })
                resolved_order_cust_handles = sorted({
                    str(r["customer_handle"]) for r in resolved_orders if r.get("customer_handle")
                })
                resolved_order_cpos = sorted({
                    str(r["customer_po"]).strip()
                    for r in resolved_orders
                    if r.get("customer_po") and str(r["customer_po"]).strip()
                })

            # 1. Shipments
            s_where: list[str] = []
            s_params: dict[str, Any] = {}
            if shipment:
                s_where.append("(shipment_number ILIKE %(sh)s OR tracking_number ILIKE %(sh)s)")
                s_params["sh"] = f"%{shipment}%"
            if order:
                if resolved_order_handles:
                    s_where.append("(order_number ILIKE %(ord)s OR order_handle = ANY(%(oh)s))")
                    s_params["oh"] = resolved_order_handles
                else:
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
            shipments: list[dict[str, Any]] = []
            if any((shipment, order, po, cust_filter, carrier, since)) and s_where:
                shipments, _ = _fetch_capped(
                    pg,
                    "SELECT shipment_number, ship_date, delivery_date, status, carrier, "
                    "tracking_number, freight_cost, freight_cost_currency, total_units, customer_po, "
                    "order_number, order_date, required_date, required_date_note, on_time, days_late, "
                    "customer, customer_chain, order_handle, customer_handle, " + _rec_pilot("shipments") + ", handle, withheld "
                    f"FROM shipments WHERE {' AND '.join(s_where)} "
                    "ORDER BY ship_date DESC NULLS LAST",
                    s_params,
                    limit,
                    section="shipments",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )

            # 2. Freight bills
            fb_where: list[str] = []
            fb_params: dict[str, Any] = {}
            all_order_handles = sorted({
                *resolved_order_handles,
                *(str(s["order_handle"]) for s in shipments if s.get("order_handle")),
            })
            if po_re:
                fb_where.append("po_reference ~* %(pore)s")
                fb_params["pore"] = po_re
            if order and all_order_handles:
                fb_where.append("order_handle = ANY(%(oh)s)")
                fb_params["oh"] = all_order_handles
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
            freight_bills: list[dict[str, Any]] = []
            if fb_where:
                freight_bills, _ = _fetch_capped(
                    pg,
                    "SELECT bill_number, tracking_number, carrier, shipper, consignee, status, "
                    "bill_date, ship_date, eta, amount, amount_currency, po_reference, incoterm, "
                    "po_handle, order_handle, handle, withheld "
                    f"FROM freight_bills WHERE {' AND '.join(fb_where)} "
                    "ORDER BY coalesce(bill_date, ship_date) DESC NULLS LAST",
                    fb_params,
                    limit,
                    section="freight_bills",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )

            # 2b. Linked sales invoices via Wave 27C order_handle / shipment_handle (with 42703 fallback)
            sales_invoices: list[dict[str, Any]] = []
            if any((order, shipment, po)):
                si_order_handles = sorted({
                    *all_order_handles,
                    *(str(fb["order_handle"]) for fb in freight_bills if fb.get("order_handle")),
                })
                si_ship_handles = sorted({str(s["handle"]) for s in shipments if s.get("handle")})
                si_order_nums = sorted({
                    s for s in (
                        order,
                        *(str(r.get("order_number") or "").strip() for r in resolved_orders),
                        *(str(s.get("order_number") or "").strip() for s in shipments),
                    )
                    if s
                })
                si_cpos = sorted({
                    *po_spellings,
                    *resolved_order_cpos,
                    *(str(s.get("customer_po") or "").strip() for s in shipments if s.get("customer_po")),
                })
                si_or_primary: list[str] = []
                si_or_legacy: list[str] = []
                si_params: dict[str, Any] = {}
                if si_order_handles:
                    si_or_primary.append("order_handle = ANY(%(oh)s)")
                    si_params["oh"] = si_order_handles
                if si_ship_handles:
                    si_or_primary.append("shipment_handle = ANY(%(sh)s)")
                    si_params["sh"] = si_ship_handles
                if si_order_nums:
                    si_or_primary.append("order_number = ANY(%(onums)s)")
                    si_or_legacy.append("order_number = ANY(%(onums)s)")
                    si_params["onums"] = si_order_nums
                if si_cpos:
                    si_or_primary.append("customer_po = ANY(%(cpos)s)")
                    si_or_legacy.append("customer_po = ANY(%(cpos)s)")
                    si_params["cpos"] = si_cpos
                if si_or_primary:
                    si_date = ""
                    if since:
                        si_date += " AND invoice_date >= %(since)s::date"
                        si_params["since"] = since
                    if until:
                        si_date += " AND invoice_date <= %(until)s::date"
                        si_params["until"] = until
                    si_primary_sql = (
                        "SELECT invoice_number, customer, customer_code, invoice_date, due_date, "
                        "order_number, customer_po, status, subtotal, subtotal_currency, "
                        "tax, tax_currency, total, total_currency, remaining, remaining_currency, "
                        "pilot, order_handle, shipment_handle, customer_handle, handle, withheld, "
                        "document_kind "
                        f"FROM sales_invoices WHERE ({' OR '.join(si_or_primary)}){si_date} "
                        "ORDER BY invoice_date DESC NULLS LAST, handle"
                    )
                    si_legacy_sql = (
                        "SELECT invoice_number, customer, customer_code, invoice_date, due_date, "
                        "order_number, customer_po, status, subtotal, subtotal_currency, "
                        "tax, tax_currency, total, total_currency, remaining, remaining_currency, "
                        "pilot, customer_handle, handle, withheld "
                        f"FROM sales_invoices WHERE ({' OR '.join(si_or_legacy) if si_or_legacy else 'FALSE'}){si_date} "
                        "ORDER BY invoice_date DESC NULLS LAST, handle"
                    )
                    try:
                        sales_invoices, _ = _fetch_capped_fallback(
                            pg,
                            si_primary_sql,
                            si_legacy_sql,
                            si_params,
                            limit,
                            section="sales_invoices",
                            truncated_sections=truncated_sections,
                            withheld_out=withheld,
                        )
                    except Exception as exc:  # noqa: BLE001 - optional on minimal test schemas without sales_invoices
                        if _is_undefined_table(exc):
                            sales_invoices = []
                        else:
                            raise

            # 3. Carrier / broker / freight AP invoices (supplier_invoices)
            ap_where: list[str] = []
            ap_params: dict[str, Any] = {}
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
            freight_ap: list[dict[str, Any]] = []
            if any((carrier, shipper_filter, po, order)) and ap_where:
                freight_ap, _ = _fetch_capped(
                    pg,
                    "SELECT supplier, supplier_code, document_number, document_type, document_date, "
                    "due_date, original_amount, original_amount_currency, amount_due, "
                    "amount_due_currency, paid, po_number, description, payee_class, " + _rec_pilot("supplier_invoices") + ", handle, withheld "
                    f"FROM supplier_invoices WHERE {' AND '.join(ap_where)} "
                    "ORDER BY document_date DESC NULLS LAST",
                    ap_params,
                    limit,
                    section="freight_ap_invoices",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )

            # 3b. Related inbound purchase orders & item lines (links inbound supplier pickups to items)
            related_pos: list[dict[str, Any]] = []
            if shipper_filter or po_spellings:
                po_w: list[str] = []
                po_w_legacy: list[str] = []
                po_p: dict[str, Any] = {}
                if po_spellings:
                    po_w.append("(po_number = ANY(%(pos)s) OR portal_po_number = ANY(%(pos)s))")
                    po_w_legacy.append("po_number = ANY(%(pos)s)")
                    po_p["pos"] = po_spellings
                elif shipper_filter:
                    po_w.append("supplier ILIKE %(sup)s")
                    po_w_legacy.append("supplier ILIKE %(sup)s")
                    po_p["sup"] = f"%{shipper_filter}%"
                if since:
                    po_w.append("expected_date >= %(since)s::date")
                    po_w_legacy.append("expected_date >= %(since)s::date")
                    po_p["since"] = since
                if until:
                    po_w.append("expected_date <= %(until)s::date")
                    po_w_legacy.append("expected_date <= %(until)s::date")
                    po_p["until"] = until
                try:
                    related_pos, _ = _fetch_capped_fallback(
                        pg,
                        "SELECT po_number, portal_po_number, supplier, item_code, description, ordered_quantity, "
                        "received_quantity, uom, po_status, expected_date, source_systems, " + _rec_pilot("purchase_order_lines") + ", "
                        "po_handle, handle, withheld "
                        f"FROM purchase_order_lines WHERE {' AND '.join(po_w)} "
                        "ORDER BY expected_date DESC NULLS LAST",
                        "SELECT po_number, supplier, item_code, description, ordered_quantity, "
                        "received_quantity, uom, po_status, expected_date, source_systems, " + _rec_pilot("purchase_order_lines") + ", "
                        "po_handle, handle, withheld "
                        f"FROM purchase_order_lines WHERE {' AND '.join(po_w_legacy)} "
                        "ORDER BY expected_date DESC NULLS LAST",
                        po_p,
                        limit,
                        section="related_purchase_orders",
                        truncated_sections=truncated_sections,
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
                    # LIMIT 15 kept: resolves which parties the names mean (mail lookup keys); more
                    # loose name matches only add other parties' mail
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
                # Always populate mention_queries for order, po, and shipment even when
                # carrier/customer/person are omitted so single-order/PO/shipment inquiries
                # find active carrier threads in one call.
                if order:
                    mention_queries.append(order)
                    ord_d = _po_digits(order)
                    if ord_d and len(ord_d) >= 4 and ord_d != order:
                        mention_queries.append(ord_d)
                    for cpo in resolved_order_cpos[:2]:
                        if len(cpo) >= 4 and cpo.lower() != order.lower():
                            mention_queries.append(cpo)
                if po:
                    mention_queries.append(po)
                    po_d = _po_digits(po)
                    if po_d and len(po_d) >= 4 and po_d != po:
                        mention_queries.append(po_d)
                if shipment:
                    mention_queries.append(shipment)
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
                if resolved_order_cust_handles:
                    cust_handles = sorted(set(cust_handles) | set(resolved_order_cust_handles))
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

                # 4d. GIN-indexed direct record-link lookup on emails for matched orders/shipments/freight_bills
                rec_email_matched: set[str] = set()
                if any((order, shipment, po)):
                    rec_em_handles = sorted({
                        h for r in (*resolved_orders, *shipments, *freight_bills, *sales_invoices)
                        for h in (r.get("handle"), r.get("order_handle"), r.get("po_handle"))
                        if h
                    })
                    if rec_em_handles:
                        try:
                            if hasattr(pg, "transaction"):
                                with pg.transaction():
                                    rec_em_rows = _fetch_dicts(
                                        pg,
                                        f"SELECT handle FROM emails WHERE {_links(pg, 'rh')} AND NOT is_bulk{date_cond} "
                                        "ORDER BY received_at DESC LIMIT 80",
                                        _with_keys({**em_p, "rh": rec_em_handles}, "rh"),
                                    )
                            else:
                                rec_em_rows = _fetch_dicts(
                                    pg,
                                    f"SELECT handle FROM emails WHERE {_links(pg, 'rh')} AND NOT is_bulk{date_cond} "
                                    "ORDER BY received_at DESC LIMIT 80",
                                    _with_keys({**em_p, "rh": rec_em_handles}, "rh"),
                                )
                            rec_hs = [r.get("handle") for r in rec_em_rows if r.get("handle")]
                            rec_email_matched.update(str(h) for h in rec_hs)
                            _add_handles(rec_hs)
                        except Exception:  # noqa: BLE001 - optional on minimal stub DBs
                            pass

                # The mail candidates (mentions [:80], narrow [:60], LIMIT 80, the first 160; [:40] below) are
                # a recall pool scored for relevance, each read with a 500-character preview over the
                # guarded view: kept as a cost bound (a carrier word can mention most mail); the list
                # shown is carrier_emails at the caller's limit, and a cut pool is named below.
                # Fetch full guarded email metadata + preview for candidate handles, then rank by relevance
                em_handles_for_docs: list[str] = list(cand_handles)
                if cand_handles:
                    if len(cand_handles) > 160:
                        _mark_truncated(truncated_sections, "carrier_emails")
                    em_rows, _ = _fetch_capped(
                        pg,
                        f"SELECT handle, subject, sender, to_addresses, cc_addresses, received_at, "
                        f"attachments, left(coalesce(said, ''), 500) AS preview, withheld "
                        f"FROM {_mail_copies(pg)} WHERE handle = ANY(%(hs)s::text[]) AND NOT is_bulk{date_cond} "
                        "ORDER BY received_at DESC NULLS LAST",
                        {**em_p, "hs": cand_handles[:160]},
                        _SECTION_ROWS_GUARD,
                        section="carrier_emails",
                        truncated_sections=truncated_sections,
                        withheld_out=withheld,
                    )
                    inv_rx = re.compile(
                        r"(\$|(?:\b(?:invoice|inv[#\s-]|freight\s+bill|carrier\s+bill|charge|rate|quote|total|amount\s+due|usd|cad)\b))",
                        re.I,
                    )
                    bol_rx = re.compile(r"\b(bol|bill of lading|pickup|pick[\s-]?up|shipment|dispatch|tracking|delivery|pallet|skid)\b", re.I)
                    extra_terms: list[str] = []
                    for tok_src in (order, po):
                        d = _po_digits(tok_src) if tok_src else ""
                        if d and len(d) >= 4:
                            extra_terms.append(d)
                    extra_terms.extend(c for c in resolved_order_cpos[:3] if len(c) >= 4)
                    terms_l = list(dict.fromkeys(
                        t.lower()
                        for t in (carrier, shipper, customer, party, destination, person, po, order, shipment, keywords, *extra_terms)
                        if t
                    ))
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
                        if str(r.get("handle") or "") in rec_email_matched:
                            score += 1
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
                    if len(scored) > limit:
                        _mark_truncated(truncated_sections, "carrier_emails")
                    carrier_emails = [x[2] for x in scored[:limit]]
                    em_handles_for_docs = [str(e["handle"]) for e in carrier_emails if e.get("handle")] + em_handles_for_docs[:40]

                msg_refs = sorted({m for eh in em_handles_for_docs if (m := _extract_msg_ref(eh))})
                if msg_refs:
                    mr_atts, _ = _fetch_capped(
                        pg,
                        "SELECT name, extension, size, handle, withheld FROM attachments "
                        "WHERE message_ref = ANY(%(mr)s) ORDER BY handle",
                        {"mr": msg_refs},
                        _SECTION_ROWS_GUARD,
                        section="shipping_documents",
                        truncated_sections=truncated_sections,
                        withheld_out=withheld,
                    )
                    for a in mr_atts:
                        ah = a.get("handle")
                        if ah and ah not in seen_att_h:
                            seen_att_h.add(ah)
                            raw_atts.append(a)
                # Also pull attachments linked directly to matched orders/shipments/freight_bills/invoices
                rec_handles = sorted({
                    h for r in (*resolved_orders, *shipments, *freight_bills, *sales_invoices)
                    for h in (r.get("handle"), r.get("po_handle"), r.get("order_handle"))
                    if h
                })
                if rec_handles:
                    rec_atts, _ = _fetch_capped(
                        pg,
                        "SELECT name, extension, size, handle, withheld FROM attachments "
                        "WHERE " + _links(pg, "rh") + " ORDER BY handle",
                        _with_keys({"rh": rec_handles}, "rh"),
                        _SECTION_ROWS_GUARD,
                        section="shipping_documents",
                        truncated_sections=truncated_sections,
                        withheld_out=withheld,
                    )
                    for a in rec_atts:
                        ah = a.get("handle")
                        if ah and ah not in seen_att_h:
                            seen_att_h.add(ah)
                            raw_atts.append(a)
                # Filter to relevant shipping/PO/order/carrier docs in Python (fast, zero full-table scan!)
                sdoc_rx = re.compile(_SHIPPING_DOC_PAT, re.I)
                po_rx = re.compile(po_re, re.I) if po_re else None
                ord_digits = _po_digits(order) if order else ""
                filtered_atts: list[dict[str, Any]] = []
                for a in raw_atts:
                    nm = str(a.get("name") or "")
                    ext = str(a.get("extension") or "").lower()
                    if ext in ("png", "jpg", "jpeg", "gif", "ico", "bmp"):
                        continue
                    if po_rx and not po_rx.search(nm):
                        continue
                    if order and order.lower() not in nm.lower() and not (
                        ord_digits and len(ord_digits) >= 4 and ord_digits in nm
                    ) and not (sdoc_rx.search(nm) and ext in ("pdf", "xlsx", "xls", "csv")):
                        continue
                    if shipment and shipment.lower() not in nm.lower() and not (
                        sdoc_rx.search(nm) and ext in ("pdf", "xlsx", "xls", "csv")
                    ):
                        continue
                    if not any((po_rx, order, shipment)):
                        if not (sdoc_rx.search(nm) or ext in ("pdf", "xlsx", "xls", "csv")):
                            continue
                    filtered_atts.append(a)
                enriched_docs = _enrich_attachments_with_emails(
                    pg, filtered_atts, withheld, since=since, until=until
                )
                if len(enriched_docs) > limit:
                    _mark_truncated(truncated_sections, "shipping_documents")
                shipping_docs = enriched_docs[:limit]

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
                **({"sales_order_count": len(resolved_orders)} if resolved_orders else {}),
                **({"sales_invoice_count": sum(1 for r in sales_invoices
                                               if r.get("document_kind") in (None, "invoice")),
                    "sales_credit_note_count": sum(1 for r in sales_invoices
                                                   if r.get("document_kind") == "credit_note"),
                    "sales_invoices_by_currency": _sum_by_currency(sales_invoices, "total", "total_currency")}
                   if sales_invoices else {}),
                "carrier_email_count": len(carrier_emails),
                "invoice_or_quote_email_count": inv_email_n,
                "pickup_or_bol_email_count": bol_email_n,
                "shipping_document_count": len(shipping_docs),
            }
            if billing_note:
                summary["billing_note"] = billing_note
            return _apply_truncation({
                "ok": True,
                "summary": summary,
                **({"sales_orders": resolved_orders} if resolved_orders else {}),
                "shipments": shipments,
                **({"sales_invoices": sales_invoices} if sales_invoices else {}),
                "freight_bills": freight_bills,
                "freight_ap_invoices": freight_ap,
                "related_purchase_orders": related_pos,
                "carrier_emails": carrier_emails,
                "shipping_documents": shipping_docs,
                "withheld_columns": sorted(withheld),
                "partial": bool(withheld),
            }, truncated_sections)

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
            truncated_sections: list[str] = []
            since_eff = since
            if since_eff is None:
                row = pg.execute("SELECT (current_date - interval '18 months')::date").fetchone()
                since_eff = row[0].isoformat() if row and row[0] else (bv.today() - dt.timedelta(days=540)).isoformat()

            # 1. Matching products LEFT JOIN stock (product_handle = p.handle): on_hand NULL = not stated, never 0
            products: list[dict[str, Any]] = []
            if queries:
                pats = [f"%{q}%" for q in queries]
                products, _ = _fetch_capped_fallback(
                    pg,
                    "SELECT p.item_code, p.name, p.item_type, p.category, p.uom, p.active, "
                    "p.blocked, p.unit_cost, p.unit_cost_currency, p.unit_price, "
                    "p.unit_price_currency, s.on_hand AS on_hand, s.on_hand_unit AS on_hand_unit, s.status AS stock_status, s.as_of AS stock_as_of, "
                    "s.stock_source, p.source_systems, p.handle, p.withheld "
                    "FROM products p LEFT JOIN stock s ON s.product_handle = p.handle "
                    "WHERE p.item_code ILIKE ANY(%(pats)s) OR p.name ILIKE ANY(%(pats)s) "
                    "ORDER BY p.active DESC NULLS LAST, p.name",
                    "SELECT p.item_code, p.name, p.item_type, p.category, p.uom, p.active, "
                    "p.blocked, p.unit_cost, p.unit_cost_currency, p.unit_price, "
                    "p.unit_price_currency, s.on_hand AS on_hand, "
                    "s.on_hand_unit AS on_hand_unit, "
                    "p.source_systems, p.handle, p.withheld "
                    "FROM products p LEFT JOIN stock s ON s.item_code = p.item_code "
                    "WHERE p.item_code ILIKE ANY(%(pats)s) OR p.name ILIKE ANY(%(pats)s) "
                    "ORDER BY p.active DESC NULLS LAST, p.name",
                    {"pats": pats},
                    limit,
                    section="products",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )
                stock_reads.say_expired(pg, products)   # "N kg in expired lots", beside on_hand

            def pricing_history(cust_name: str, section: str) -> list[dict[str, Any]]:
                clauses = [
                    "(customer ILIKE %(c)s OR customer_chain ILIKE %(c)s)",
                    "invoice_date >= %(since)s::date",
                ]
                params: dict[str, Any] = {"c": f"%{cust_name}%", "since": since_eff}
                if queries:
                    clauses.append("(item_code ILIKE ANY(%(pats)s) OR item_name ILIKE ANY(%(pats)s) OR description ILIKE ANY(%(pats)s))")
                    params["pats"] = [f"%{q}%" for q in queries]
                rows, _ = _fetch_capped(
                    pg,
                    "SELECT item_code, max(item_name) AS item_name, quantity_unit, "
                    "unit_price_currency, " + _rec_pilot("sales_invoice_lines") + ", "
                    "count(*) AS invoice_lines, sum(quantity) AS total_qty, "
                    "min(unit_price) AS min_unit_price, max(unit_price) AS max_unit_price, "
                    "round(avg(unit_price)::numeric, 4) AS avg_unit_price, "
                    "round(avg(margin_pct)::numeric, 2) AS avg_margin_pct, "
                    "max(invoice_date) AS last_invoiced, "
                    "max(invoice_handle) AS sample_invoice_handle "
                    f"FROM sales_invoice_lines WHERE {' AND '.join(clauses)} "
                    "GROUP BY item_code, quantity_unit, unit_price_currency, " + _ms.bc_pilot_sql("sales_invoice_lines") + " "
                    "ORDER BY last_invoiced DESC NULLS LAST, invoice_lines DESC",
                    params,
                    limit,
                    section=section,
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )
                return rows

            cust_history = pricing_history(customer, "customer_pricing") if customer else []
            ref_history = pricing_history(ref_customer, "reference_pricing") if ref_customer else []

            # 2. Recent quotes
            quote_parties = [p for p in (customer, ref_customer) if p]
            quotes: list[dict[str, Any]] = []
            if quote_parties:
                quotes, _ = _fetch_capped(
                    pg,
                    "SELECT quote_number, quote_kind, party, status, quote_date, valid_until, "
                    "total, total_currency, order_number, handle, withheld "
                    "FROM quotes WHERE party ILIKE ANY(%(pats)s) "
                    "ORDER BY quote_date DESC NULLS LAST",
                    {"pats": [f"%{p}%" for p in quote_parties]},
                    _SECTION_ROWS_GUARD,
                    section="quotes",
                    truncated_sections=truncated_sections,
                    withheld_out=withheld,
                )

            # 3. Price-list / quote files in SharePoint & email attachments (GIN party_handles, ACL-filtered)
            doc_pats = [f"%{p}%" for p in quote_parties]
            sp_files: list[dict[str, Any]] = []
            price_attachments: list[dict[str, Any]] = []
            if doc_pats:
                pdoc_rx = re.compile(_PRICING_DOC_PAT, re.I)
                c_profs = _fetch_dicts(  # LIMIT 20 kept: resolves which customers are meant (as LIMIT 15 above)
                    pg,
                    "SELECT handle, party_handles FROM customers "
                    "WHERE name ILIKE ANY(%(pats)s) OR chain ILIKE ANY(%(pats)s) LIMIT 20",
                    {"pats": doc_pats},
                )
                c_ph = sorted({h for r in c_profs for h in ([*(r.get("party_handles") or ()), r.get("handle")]) if h})
                if c_ph:
                    raw_sp, _ = _fetch_capped(
                        pg,
                        "SELECT name, path, modified_date, size, mime_type, handle, withheld "
                        "FROM sharepoint_files WHERE customers && %(ph)s::text[] "
                        "ORDER BY modified_at DESC NULLS LAST",
                        {"ph": c_ph},
                        _SECTION_ROWS_GUARD,
                        section="sharepoint_files",
                        truncated_sections=truncated_sections,
                        withheld_out=withheld,
                    )
                    matched_sp = [
                        f for f in raw_sp
                        if pdoc_rx.search(str(f.get("name") or "")) or pdoc_rx.search(str(f.get("path") or ""))
                    ]
                    sp_files = matched_sp
                    raw_att, _ = _fetch_capped(
                        pg,
                        "SELECT name, extension, size, handle, withheld FROM attachments "
                        "WHERE customers && %(ph)s::text[] ORDER BY handle",
                        {"ph": c_ph},
                        _SECTION_ROWS_GUARD,
                        section="email_attachments",
                        truncated_sections=truncated_sections,
                        withheld_out=withheld,
                    )
                    matched_att = [a for a in raw_att if pdoc_rx.search(str(a.get("name") or ""))]
                    price_attachments = _enrich_attachments_with_emails(pg, matched_att, withheld)

            return _apply_truncation({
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
            }, truncated_sections)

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
