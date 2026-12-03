"""Ask's own inspection of the figures an answer rests on (Genie "Inspect"), with no model call.

Every named measure a session read (``plx.sql {"measure": ...}``) is read again, as the same
reader through the same host, in ONE statement that joins the measure's own statement to its
second path (``measures.reconcile_statement``: the same figure from another view of the same
facts, declared in the catalogue, e.g. invoice lines against invoice subtotals) part by part,
and returns per currency (or unit) both totals, both row counts, the rows with no readable
value and how many parts differ. From that and the measure result itself it says:

* second path: whether the figure re-derived another way agrees (per currency, every part);
* rows: how many rows the figure counts, how many held no readable value, what a stated
  exclusion (a parameter) left out;
* period: the window the measure read, and that it is still running when it reaches today;
* currency: currencies are kept apart, and the answer prints no sum across them.

A measure with no second path, or a call the second path cannot say (a comparison, a rate,
a breakdown the other view lacks), is still checked for rows, period and currency and says
so ("not re-derived: ..."): nothing is silently skipped. A read that fails is said as
``not_checked`` with its reason. The figures are compared as ``Decimal`` to the cent.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

log = logging.getLogger("operator_api.ask")

TOOL = "plx.sql"
CENT = Decimal("0.01")


@dataclass
class Check:
    kind: str                 # second_path | rows | period | currency
    ok: Optional[bool]        # None: said, not judged (a note)
    plain: str
    detail: str


@dataclass
class Inspection:
    status: str               # agrees | disagrees | partial | not_checked
    checks: list[Check] = field(default_factory=list)
    seconds: float = 0.0
    why: Optional[str] = None

    @property
    def plain(self) -> str:
        """The one 'Checked: ...' line for every reader."""
        if self.status == "not_checked":
            return f"Not checked: {self.why or 'nothing to check'}."
        said = [c.plain for c in self.checks if c.plain]
        head = "Check found a problem: " if self.status == "disagrees" else "Checked: "
        return head + "; ".join(said) + "."

    @property
    def detail(self) -> list[str]:
        """Each check with its figures and statements, for an Advanced reader."""
        return [c.detail for c in self.checks if c.detail]

    def payload(self) -> dict[str, Any]:
        return {"status": self.status, "plain": self.plain, "detail": self.detail,
                "seconds": round(self.seconds, 1)}


def _value(cell: Any) -> Any:
    if type(cell) is dict:
        ut = cell.get("untrusted_text")
        return ut if type(ut) is str else cell
    if isinstance(cell, Mapping) and isinstance(cell.get("untrusted_text"), str):
        return cell["untrusted_text"]
    return cell


def _decimal(cell: Any) -> Optional[Decimal]:
    v = _value(cell)
    if v is None or isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _parsed(result: Any) -> Any:
    if isinstance(result, str):
        try:
            return json.loads(result)
        except ValueError:
            return None
    if isinstance(result, list):   # MCP content blocks: the first text block's JSON
        for block in result:
            if isinstance(block, Mapping) and block.get("type") == "text":
                return _parsed(block.get("text"))
        return None
    return result


def measure_key(args: Mapping[str, Any]) -> str:
    """Canonical deduplication key for one named-measure ``plx.sql`` call."""
    return json.dumps(args, sort_keys=True, default=str)


def measure_calls(events: Sequence[Mapping[str, Any]]) -> list[tuple[dict, dict]]:
    """(arguments, result) of each measure call the session made that returned rows, once
    each (the same arguments twice are one figure)."""
    out, seen = [], set()
    for e in events:
        if e.get("type") != "tool_call" or e.get("name") != "plx.sql" or e.get("is_error"):
            continue
        args = e.get("arguments") or e.get("input") or {}
        if not isinstance(args, Mapping) or not isinstance(args.get("measure"), str):
            continue
        got = _parsed(e.get("result"))
        if not isinstance(got, Mapping) or "error" in got or not got.get("columns"):
            continue
        key = measure_key(args)
        if key in seen:
            continue
        seen.add(key)
        out.append((dict(args), dict(got)))
    return out


def only_measures(events: Sequence[Mapping[str, Any]]) -> bool:
    """Every read the session made was a named measure (no statement of its own, no search,
    no record read): what ``inspect`` reads again covers every figure."""
    reads = [e for e in events if e.get("type") == "tool_call"
             and str(e.get("name") or "").startswith("plx.")
             and e.get("name") not in ("plx.legs",)]
    if not reads:
        return False
    for e in reads:
        args = e.get("arguments") or e.get("input") or {}
        if e.get("name") != TOOL or not isinstance(args, Mapping):
            return False
        if not (isinstance(args.get("measure"), str) or args.get("measure") is True
                or "describe" in args):
            return False
    return bool(measure_calls(events))


_PACKAGE_TOOLS = frozenset({
    "plx.purchase_order_package",
    "plx.party_relationship_brief",
    "plx.shipment_cost_package",
    "plx.pricing_catalog_brief",
})
_STATE_PACKAGE_TOOLS = _PACKAGE_TOOLS | frozenset({
    "plx.po_lifecycle",
    "plx.production",
    "plx.projects",
})


def measures_grounded(events: Sequence[Mapping[str, Any]], *, max_sql_reads: int = 3) -> bool:
    """True when the session answered from governed measure(s) plus at most a small set of
    clean, complete, zero-error, non-truncated ``plx.sql`` reads (no search/open calls).
    Checks ``limit_hit`` and ``truncated`` on every SQL event (including paginated calls)."""
    if not measure_calls(events):
        return False
    reads = [e for e in events if e.get("type") == "tool_call"
             and str(e.get("name") or "").startswith("plx.")
             and e.get("name") not in ("plx.legs",)]
    if not reads:
        return False
    data_reads = 0
    for e in reads:
        args = e.get("arguments") or e.get("input") or {}
        if e.get("name") != TOOL or not isinstance(args, Mapping):
            return False
        if e.get("is_error"):
            return False
        got = _parsed(e.get("result"))
        if not isinstance(got, Mapping) or "error" in got:
            return False
        if "describe" in args and not any(
                args.get(k) for k in ("sql", "measure", "record", "names", "chain")):
            continue
        prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
        if prof.get("limit_hit") or got.get("truncated"):
            return False
        if args.get("page"):
            continue
        data_reads += 1
        if data_reads > max_sql_reads:
            return False
    return data_reads > 0


def _package_has_results(name: str, got: Mapping[str, Any]) -> bool:
    """True when a package tool returned at least one primary record (never True for
    empty/not-found lookups)."""
    if name == "plx.purchase_order_package":
        pos = got.get("purchase_orders")
        return got.get("po_count") != 0 and isinstance(pos, list) and len(pos) > 0
    if name == "plx.party_relationship_brief":
        return any(isinstance(got.get(k), list) and len(got[k]) > 0
                   for k in ("customers", "suppliers"))
    if name == "plx.shipment_cost_package":
        return any(isinstance(got.get(k), list) and len(got[k]) > 0
                   for k in ("shipments", "freight_bills", "freight_ap_invoices",
                             "related_purchase_orders", "carrier_emails", "shipping_documents"))
    if name == "plx.pricing_catalog_brief":
        if any(isinstance(got.get(k), list) and len(got[k]) > 0 for k in ("products", "quotes")):
            return True
        for key in ("customer_pricing", "reference_pricing"):
            sec = got.get(key)
            if isinstance(sec, Mapping) and isinstance(sec.get("items"), list) and sec["items"]:
                return True
        pfiles = got.get("price_files")
        if isinstance(pfiles, Mapping) and any(
                isinstance(pfiles.get(k), list) and len(pfiles[k]) > 0
                for k in ("sharepoint_files", "email_attachments")):
            return True
        return False
    if name == "plx.po_lifecycle":
        pos = got.get("pos")
        return isinstance(pos, list) and len(pos) > 0
    if name == "plx.production":
        if got.get("section") == "summary":
            return bool(got.get("ok"))
        items = got.get("items") or got.get("runs")
        return isinstance(items, list) and len(items) > 0
    if name == "plx.projects":
        if isinstance(got.get("project"), Mapping):
            return True
        items = got.get("items") or got.get("projects")
        return isinstance(items, list) and len(items) > 0
    return False


def single_package_only(events: Sequence[Mapping[str, Any]]) -> bool:
    """True when the session answered using a single clean, non-empty package tool call
    (no other non-describe data reads, zero errors, no truncation), so ``plx.legs``
    ceremony is unnecessary."""
    reads = [e for e in events if e.get("type") == "tool_call"
             and str(e.get("name") or "").startswith("plx.")
             and e.get("name") not in ("plx.legs",)]
    if not reads:
        return False
    pkg_count = 0
    for e in reads:
        name = str(e.get("name") or "")
        args = e.get("arguments") or e.get("input") or {}
        if name == TOOL and isinstance(args, Mapping) and "describe" in args and not any(
                args.get(k) for k in ("sql", "measure", "record", "names", "chain")):
            continue
        if name not in _PACKAGE_TOOLS or e.get("is_error"):
            return False
        got = _parsed(e.get("result"))
        if not isinstance(got, Mapping) or "error" in got:
            return False
        if got.get("truncated") or got.get("partial"):
            return False
        if not _package_has_results(name, got):
            return False
        pkg_count += 1
    return pkg_count == 1


def package_grounded(events: Sequence[Mapping[str, Any]], *, max_sql_reads: int = 2) -> bool:
    """True when the session answered from a single clean, non-empty, non-truncated package
    or record-state tool call (``plx.purchase_order_package``, ``plx.po_lifecycle``,
    ``plx.party_relationship_brief``, ``plx.shipment_cost_package``,
    ``plx.pricing_catalog_brief``, ``plx.production``, ``plx.projects``) plus at most
    ``max_sql_reads`` clean, complete, zero-error, non-truncated ``plx.sql`` helper reads
    (no ``plx.search`` or ``plx.open`` calls)."""
    reads = [e for e in events if e.get("type") == "tool_call"
             and str(e.get("name") or "").startswith("plx.")
             and e.get("name") not in ("plx.legs",)]
    if not reads:
        return False
    pkg_count = 0
    sql_count = 0
    for e in reads:
        name = str(e.get("name") or "")
        args = e.get("arguments") or e.get("input") or {}
        if e.get("is_error"):
            return False
        got = _parsed(e.get("result"))
        if not isinstance(got, Mapping) or "error" in got:
            return False
        if name == TOOL:
            if not isinstance(args, Mapping):
                return False
            if "describe" in args and not any(
                    args.get(k) for k in ("sql", "measure", "record", "names", "chain")):
                continue
            prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
            if prof.get("limit_hit") or got.get("truncated"):
                return False
            if args.get("page"):
                continue
            sql_count += 1
            if sql_count > max_sql_reads:
                return False
        elif name in _STATE_PACKAGE_TOOLS:
            if (got.get("truncated") or got.get("partial")
                    or got.get("next_offset") is not None
                    or got.get("next_cursor") is not None):
                return False
            if not _package_has_results(name, got):
                return False
            pkg_count += 1
            if pkg_count > 1:
                return False
        else:
            return False
    return pkg_count == 1


# ----------------------------------------------------------------------------- deterministic derived tracing

_DASH_TABLE = str.maketrans({
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
    "\u2014": "-", "\u2015": "-", "\u2212": "-",
})
_ISO_OR_STAMP = re.compile(
    r"^\s*(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?:[T\s].*)?$"
)
_TEXT_DATES = re.compile(
    r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?:[T ][0-9:.+Z-]{4,})?"
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+(?:19|20)\d{2})?\b"
    r"|\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?(?:,?\s+(?:19|20)\d{2})?\b",
    re.I,
)
_NUM_TOKEN_RX = re.compile(
    r"^-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?$"
)
_UNIT_NUM_RX = re.compile(r"^([0-9]+(?:\.[0-9]+)?)([A-Za-z]{1,3})$")
# Strict token boundaries so hyphenated codes (PO-10001, ITEM-1234) never inject negative numbers.
_FREE_NUM_RX = re.compile(
    r"(?<![A-Za-z0-9_./#-])"
    r"(?P<pre>(?:CA|US|C|U)?\$[ \t]*|(?:CAD|USD|EUR|GBP|AUD|CHF)[ \t]+)?"
    r"(?P<num>-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)"
    r"(?P<suf>[ \t]*(?:CAD|USD|EUR|GBP|AUD|CHF)\b)?"
    r"(?![A-Za-z0-9_./])"
)
_ISO_CCY = frozenset({"CAD", "USD", "EUR", "GBP", "AUD", "CHF"})
_NON_ARITH_COLS = frozenset({
    "id", "handle", "cite", "citation", "as_of", "date", "zip", "postal", "phone",
    "invoice_number", "order_number", "po_number", "document_number", "supplier_po_number",
    "customer_po", "item_code", "supplier_code", "customer_code", "account_code",
    "batch_number", "lot_number", "tracking_number", "reference", "ref",
})
_COUNT_LIKE_COLS = frozenset({
    "row_count", "unread_cells", "current_rows", "previous_rows", "n", "count",
    "rows", "items", "lines", "orders", "invoices", "days", "days_late", "days_overdue",
    "qty", "quantity", "open_qty", "received_qty", "ordered_qty", "on_hand",
})
_ROW_SUBSET_COUNT_COLS = frozenset({
    "row_count", "unread_cells", "n", "count", "rows", "items", "lines", "orders", "invoices",
})
_SKIP_TEXT_KEYS = frozenset({"cite", "result", "ref", "handle", "citation", "origin"})
_DERIVED_TOL = Decimal("0.02")
_DERIVED_BUDGET_S = 0.012        # hard 12 ms wall-clock budget per resolve_derived call
_MAX_SCAN_ROWS = 200             # cap rows scanned per SQL table
_MAX_TABLE_CELLS = 600           # cap numeric cells scanned per table (keeps 250x15 < 5 ms)
_MAX_SUM_K = 8
_MAX_DFS_CANDIDATES = 40
_MAX_TOTAL_DFS_NODES = 1500      # global DFS node cap across entire resolve_derived call


def _norm_dashes(text: str) -> str:
    return text if text.isascii() else text.translate(_DASH_TABLE)


def _walk_strings(value: Any, out: list[str], *, cap: int = 8000) -> None:
    if len(out) >= cap:
        return
    t = type(value)
    if t is str:
        if value:
            out.append(value)
    elif t is dict:
        for k, v in value.items():
            if k not in _SKIP_TEXT_KEYS:
                _walk_strings(v, out, cap=cap)
                if len(out) >= cap:
                    return
    elif t is list or t is tuple:
        for v in value:
            _walk_strings(v, out, cap=cap)
            if len(out) >= cap:
                return
    elif t is int or t is float or t is Decimal:
        out.append(format(Decimal(repr(value)) if t is float else Decimal(value), "f"))
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if k not in _SKIP_TEXT_KEYS:
                _walk_strings(v, out, cap=cap)
                if len(out) >= cap:
                    return


def _to_cents(d: Decimal) -> int:
    return int(round(float(d) * 100.0))


def _has_over_n_decimals(v: Decimal, n: int) -> bool:
    q = Decimal(1).scaleb(-n)
    return v != v.quantize(q, rounding=ROUND_HALF_UP)


def _is_non_arith_col(col: str) -> bool:
    low = col.strip().lower()
    if not low or low in _NON_ARITH_COLS:
        return True
    if low.endswith(("_date", "_at", "_id", "_number", "_code", "_currency", "_unit")):
        return True
    return False


def _norm_ccy_tag(val: Any) -> Optional[str]:
    v = _value(val)
    if type(v) is str:
        u = v.strip().upper()
        if u in _ISO_CCY:
            return u
    return None


@dataclass
class _PoolIndex:
    """Precomputed signed arithmetic index for a single currency/column pool."""
    bkey: str
    values: list[Decimal]
    signed_sum: Decimal
    min_val: Decimal
    max_val: Decimal
    all_neg: bool
    same_sign: bool
    cents_map: dict[int, list[Decimal]]
    over2_vals: list[Decimal]
    frac_vals: list[Decimal]
    allow_k_sum: bool = True

    @classmethod
    def build(cls, bkey: str, values: Sequence[Decimal], *, allow_k_sum: bool = True) -> "_PoolIndex":
        vals = list(values)
        signed_sum = Decimal(0)
        min_val = vals[0] if vals else Decimal(0)
        max_val = vals[0] if vals else Decimal(0)
        has_pos = False
        has_neg = False
        cents_map: dict[int, list[Decimal]] = {}
        over2_vals: list[Decimal] = []
        frac_vals: list[Decimal] = []
        for v in vals:
            signed_sum += v
            if v < min_val:
                min_val = v
            if v > max_val:
                max_val = v
            if v > 0:
                has_pos = True
            elif v < 0:
                has_neg = True
            c = _to_cents(v)
            lst = cents_map.setdefault(c, [])
            if len(lst) < 2:
                lst.append(v)
            exp = v.as_tuple().exponent
            if type(exp) is int and exp < 0:
                if exp < -2 and v != v.quantize(CENT, rounding=ROUND_HALF_UP):
                    frac_vals.append(v)
                    over2_vals.append(v)
                elif v != v.to_integral_value():
                    frac_vals.append(v)
        return cls(
            bkey=bkey,
            values=vals,
            signed_sum=signed_sum,
            min_val=min_val,
            max_val=max_val,
            all_neg=(has_neg and not has_pos),
            same_sign=not (has_pos and has_neg),
            cents_map=cents_map,
            over2_vals=over2_vals,
            frac_vals=frac_vals,
            allow_k_sum=allow_k_sum,
        )


@dataclass
class _EvidencePools:
    haystack: str
    col_pools: list[_PoolIndex]
    ccy_pools: list[_PoolIndex]         # explicit ISO currency pools across tables/packages
    count_diffs: set[Decimal]           # dedicated per-result (profile.rows - len(rows)) diffs
    profile_totals: list[tuple[str, Decimal]]  # (bkey, total) from profile.columns[*].sum
    pct_groups: list[tuple[str, list[Decimal], list[Decimal]]]  # (bkey, numerators, denominators)
    row_ratios: list[tuple[str, Decimal, Decimal]]  # same-row (bkey, a, b) pairs for ratio checks
    seen_currencies: set[str]
    free_chunks: list[str]
    free_pools: Optional[list[_PoolIndex]] = None


def _extract_free_numbers(text: str, buckets: dict[str, list[Decimal]], seen_ccy: set[str]) -> None:
    """Extract numeric amounts/counts from free text (emails, snippets, attachments),
    keeping explicit ISO currencies in separate buckets, enforcing strict token boundaries
    (so hyphenated codes like PO-10001 never inject -10001), and excluding dates/long IDs."""
    if not text:
        return
    cleaned = _TEXT_DATES.sub(" ", text)
    for pre, raw, suf in _FREE_NUM_RX.findall(cleaned):
        has_ccy = False
        ccy = "*"
        if suf:
            su = suf.strip().upper()
            if su in _ISO_CCY:
                ccy, has_ccy = su, True
        if not has_ccy and pre:
            pu = pre.strip().upper()
            if pu in _ISO_CCY:
                ccy, has_ccy = pu, True
            elif pu in ("CA$", "C$"):
                ccy, has_ccy = "CAD", True
            elif pu in ("US$", "U$"):
                ccy, has_ccy = "USD", True
        if has_ccy:
            seen_ccy.add(ccy)
        # Skip bare 7+ digit numbers without commas/decimals/currency (invoice/PO/phone IDs)
        if not has_ccy and not pre and "," not in raw and "." not in raw and len(raw.lstrip("-")) >= 7:
            continue
        try:
            d = Decimal(raw.replace(",", "") if "," in raw else raw)
        except InvalidOperation:
            continue
        if not d.is_finite():
            continue
        buckets.setdefault(ccy, []).append(d)


def _walk_package_numbers(
    value: Any,
    ccy_buckets: dict[str, list[Decimal]],
    pkg_untagged: list[Decimal],
    seen_ccy: set[str],
    free_chunks: list[str],
    *,
    inherited_ccy: Optional[str] = None,
    depth: int = 0,
) -> None:
    """Walk structured package-tool dicts with sibling currency awareness so CAD/USD fields
    stay cleanly separated instead of flattening into untagged newline strings."""
    if depth > 8:
        return
    t = type(value)
    if t is dict or isinstance(value, Mapping):
        sibling_ccy = (
            _norm_ccy_tag(value.get("currency"))
            or _norm_ccy_tag(value.get("ccy"))
            or _norm_ccy_tag(value.get("total_currency"))
            or inherited_ccy
        )
        if sibling_ccy:
            seen_ccy.add(sibling_ccy)
        for k, v in value.items():
            if k in _SKIP_TEXT_KEYS:
                continue
            ks = str(k)
            if _is_non_arith_col(ks):
                continue
            own_ccy = _norm_ccy_tag(value.get(f"{ks}_currency")) or sibling_ccy
            if own_ccy:
                seen_ccy.add(own_ccy)
            raw_v = _value(v)
            vt = type(raw_v)
            if vt is bool or raw_v is None:
                continue
            if vt in (int, float, Decimal):
                d = _decimal(raw_v)
                if d is not None and d.is_finite():
                    if own_ccy and ks.lower() not in _COUNT_LIKE_COLS:
                        ccy_buckets.setdefault(own_ccy, []).append(d)
                    else:
                        pkg_untagged.append(d)
            elif vt is str:
                if raw_v and raw_v[0] in "-0123456789" and not _ISO_OR_STAMP.match(raw_v):
                    d = _decimal(raw_v)
                    if d is not None and d.is_finite():
                        if own_ccy and ks.lower() not in _COUNT_LIKE_COLS:
                            ccy_buckets.setdefault(own_ccy, []).append(d)
                        else:
                            pkg_untagged.append(d)
                        continue
                if raw_v:
                    free_chunks.append(raw_v)
            elif vt in (dict, list, tuple) or isinstance(raw_v, Mapping):
                _walk_package_numbers(
                    raw_v, ccy_buckets, pkg_untagged, seen_ccy, free_chunks,
                    inherited_ccy=own_ccy, depth=depth + 1,
                )
    elif t is list or t is tuple:
        for item in value[:_MAX_SCAN_ROWS]:
            _walk_package_numbers(
                item, ccy_buckets, pkg_untagged, seen_ccy, free_chunks,
                inherited_ccy=inherited_ccy, depth=depth + 1,
            )


def _collect_evidence_pools(
    events: Sequence[Mapping[str, Any]],
    asked: Sequence[str] = (),
    files: Sequence[str] = (),
    *,
    need_text: bool = True,
    need_numbers: bool = True,
    need_ratios: bool = True,
    code_needles: Optional[dict[str, re.Pattern[str]]] = None,
    found_codes: Optional[set[str]] = None,
    deadline: float = 0.0,
) -> _EvidencePools:
    """Collect structured SQL/package pools and match code needles in one bounded pass."""
    from .ask_refs import EVIDENCE_TOOLS, _parsed as _ref_parsed

    pending_codes = dict(code_needles) if code_needles else {}
    matched_codes = found_codes if found_codes is not None else set()
    free_chunks: list[str] = []
    col_pools: list[_PoolIndex] = []
    ccy_buckets: dict[str, list[Decimal]] = {}
    ccy_sources: Counter[str] = Counter()
    count_diffs: set[Decimal] = set()
    profile_totals: list[tuple[str, Decimal]] = []
    pct_groups: list[tuple[str, list[Decimal], list[Decimal]]] = []
    row_ratios: list[tuple[str, Decimal, Decimal]] = []
    seen_currencies: set[str] = set()

    def _scan_codes_in(chunks: Sequence[str]) -> None:
        if not pending_codes or not chunks:
            return
        blob = _norm_dashes("\n".join(chunks)).lower()
        done_keys = [k for k, rx in pending_codes.items() if rx.search(blob)]
        for k in done_keys:
            matched_codes.add(k)
            pending_codes.pop(k, None)

    for event in events:
        if deadline and time.monotonic() >= deadline:
            break
        if event.get("type") != "tool_call" or event.get("is_error"):
            continue
        name = str(event.get("name") or "")
        if name not in EVIDENCE_TOOLS:
            continue
        got = _ref_parsed(event.get("result"))
        if got is None or (isinstance(got, Mapping) and got.get("error")):
            continue

        if need_text and pending_codes:
            ev_chunks: list[str] = []
            _walk_strings(got, ev_chunks, cap=3000)
            _scan_codes_in(ev_chunks)

        if not need_numbers:
            if not pending_codes:
                break
            continue

        # 1. Structured SQL / document table rows
        if isinstance(got, Mapping) and type(got.get("columns")) is list                 and type(got.get("rows")) is list:
            cols = [str(_value(c) or "") for c in got["columns"]]
            col_idx = {c.lower(): i for i, c in enumerate(cols)}
            table_ccy_idx = next(
                (col_idx[k] for k in ("currency", "revenue_currency", "ccy", "total_currency")
                 if k in col_idx),
                None,
            )
            table_unit_idx = next(
                (col_idx[k] for k in ("quantity_unit", "unit", "uom") if k in col_idx),
                None,
            )
            col_meta: list[tuple[int, str, Optional[int], Optional[int], bool]] = []
            for ci, col in enumerate(cols):
                if _is_non_arith_col(col):
                    continue
                clow = col.lower()
                col_meta.append((
                    ci, clow, col_idx.get(f"{clow}_currency"),
                    col_idx.get(f"{clow}_unit"), clow in _COUNT_LIKE_COLS,
                ))

            rows_list = got["rows"]
            per_col: dict[tuple[int, str], list[Decimal]] = {}
            table_count_nums: list[Decimal] = []
            table_cells = 0

            for row_i, r in enumerate(rows_list[:_MAX_SCAN_ROWS]):
                if table_cells >= _MAX_TABLE_CELLS:
                    break
                if (row_i & 7) == 0 and deadline and time.monotonic() >= deadline:
                    break
                cells = (r.get("cells") if type(r) is dict or isinstance(r, Mapping) else r) or ()
                n_cells = len(cells)
                row_ccy = None
                if table_ccy_idx is not None and table_ccy_idx < n_cells:
                    row_ccy = _norm_ccy_tag(cells[table_ccy_idx])
                    if row_ccy:
                        seen_currencies.add(row_ccy)
                row_unit = None
                if table_unit_idx is not None and table_unit_idx < n_cells:
                    uv = _value(cells[table_unit_idx])
                    if type(uv) is str and uv.strip():
                        row_unit = uv.strip().upper()

                row_nums: list[tuple[str, Decimal]] = []
                for ci, clow, own_ccy_idx, own_unit_idx, is_cnt in col_meta:
                    if ci >= n_cells:
                        continue
                    raw = _value(cells[ci])
                    if raw is None or type(raw) is bool:
                        continue
                    if type(raw) is str and (not raw or raw[0] not in "-0123456789" or _ISO_OR_STAMP.match(raw)):
                        continue
                    d = _decimal(raw)
                    if d is None or not d.is_finite():
                        continue
                    table_cells += 1
                    if own_ccy_idx is not None and own_ccy_idx < n_cells:
                        oc = _norm_ccy_tag(cells[own_ccy_idx])
                        if oc:
                            seen_currencies.add(oc)
                        bkey = oc or ""
                    elif row_ccy and not is_cnt:
                        bkey = row_ccy
                    elif own_unit_idx is not None and own_unit_idx < n_cells:
                        ou = _value(cells[own_unit_idx])
                        bkey = f"u:{ou.strip().upper()}" if type(ou) is str and ou.strip() else ""
                    elif row_unit and not is_cnt:
                        bkey = f"u:{row_unit}"
                    else:
                        bkey = ""
                    per_col.setdefault((ci, bkey), []).append(d)
                    if bkey in _ISO_CCY:
                        ccy_buckets.setdefault(bkey, []).append(d)
                    if clow in _ROW_SUBSET_COUNT_COLS and d > 0:
                        table_count_nums.append(d)
                    if need_ratios and len(row_nums) < 8:
                        row_nums.append((bkey, d))
                    if table_cells >= _MAX_TABLE_CELLS:
                        break
                # Same-row ratio pairs (e.g. amount / qty on the same row), only if needed
                if need_ratios and len(row_nums) >= 2 and len(row_ratios) < 400:
                    for i in range(len(row_nums)):
                        bi, vi = row_nums[i]
                        if vi == 0:
                            continue
                        for j in range(len(row_nums)):
                            if i == j:
                                continue
                            bj, vj = row_nums[j]
                            if vj <= 0:
                                continue
                            if bi in _ISO_CCY and bj in _ISO_CCY and bi != bj:
                                continue
                            rb = bi if bi in _ISO_CCY else (bj if bj in _ISO_CCY else "")
                            row_ratios.append((rb, vi, vj))

            # Build per-column indexes and percentage groups (denominator = column sum!)
            prof = got.get("profile")
            prof_rows = prof.get("rows") if (type(prof) is dict or isinstance(prof, Mapping)) else None
            shown_n = len(rows_list)
            rcount = got.get("row_count")
            # Dedicated per-result count-difference check (e.g. 1,780 - 68 = 1,712)
            if type(prof_rows) is int and prof_rows > 0:
                if 0 < shown_n < prof_rows:
                    count_diffs.add(Decimal(prof_rows - shown_n))
                if type(rcount) is int and 0 < rcount < prof_rows:
                    count_diffs.add(Decimal(prof_rows - rcount))
                # Percentage of total rows (count cell / profile.rows, or shown / profile.rows)
                row_nums_pct = [*table_count_nums]
                if 0 < shown_n < prof_rows:
                    row_nums_pct.append(Decimal(shown_n))
                if row_nums_pct:
                    pct_groups.append(("", row_nums_pct, [Decimal(prof_rows)]))

            # Profile column sums: ONLY for single-value rounding & percentage denominators
            # (NEVER mixed with row cells into sum/diff pools!)
            prof_col_sums: dict[tuple[str, str], Decimal] = {}
            if type(prof) is dict or isinstance(prof, Mapping):
                for cstat in prof.get("columns") or ():
                    if not (type(cstat) is dict or isinstance(cstat, Mapping)):
                        continue
                    cname = str(cstat.get("column") or "").lower()
                    sv = cstat.get("sum")
                    if type(sv) is list:
                        for item in sv:
                            if type(item) is dict or isinstance(item, Mapping):
                                sc = _norm_ccy_tag(item.get("currency"))
                                sd = _decimal(item.get("sum"))
                                if sc:
                                    seen_currencies.add(sc)
                                if sd is not None and sd.is_finite():
                                    bkey = sc or ""
                                    profile_totals.append((bkey, sd))
                                    if cname:
                                        prof_col_sums[(cname, bkey)] = sd
                    elif sv is not None:
                        sd = _decimal(sv)
                        if sd is not None and sd.is_finite():
                            profile_totals.append(("", sd))
                            if cname:
                                prof_col_sums[(cname, "")] = sd

            for (ci, bkey), vals in per_col.items():
                if deadline and time.monotonic() >= deadline:
                    break
                if not vals:
                    continue
                if bkey in _ISO_CCY:
                    ccy_sources[bkey] += 1
                idx = _PoolIndex.build(bkey, vals, allow_k_sum=True)
                col_pools.append(idx)
                denoms: list[Decimal] = []
                if len(vals) >= 2 and idx.signed_sum > 0 and idx.same_sign:
                    denoms.append(idx.signed_sum)
                cname = cols[ci].lower()
                psum = prof_col_sums.get((cname, bkey))
                if psum is not None and psum > 0:
                    denoms.append(psum)
                if denoms:
                    pct_groups.append((bkey, vals, denoms))
                # Column average (signed_sum / len(vals)) as a structured ratio
                if need_ratios and len(vals) >= 2 and idx.signed_sum != 0:
                    row_ratios.append((bkey, idx.signed_sum, Decimal(len(vals))))

        elif name in _PACKAGE_TOOLS and isinstance(got, Mapping):
            # 2. Structured package tool dicts with sibling currency awareness
            pkg_untagged: list[Decimal] = []
            before_ccy = {k: len(v) for k, v in ccy_buckets.items()}
            _walk_package_numbers(got, ccy_buckets, pkg_untagged, seen_currencies, free_chunks)
            for k, v in ccy_buckets.items():
                if len(v) > before_ccy.get(k, 0):
                    # Package fields may span multiple sections/lists; always index them
                    ccy_sources[k] += 2
            if len(pkg_untagged) >= 2:
                col_pools.append(_PoolIndex.build("", pkg_untagged, allow_k_sum=False))
        else:
            # 3. Non-SQL text read (plx.open, plx.search): defer free-text number extraction
            _walk_strings(got, free_chunks)

    for extra in (*asked, *files):
        txt = str(extra or "")
        if txt:
            if need_text and pending_codes:
                _scan_codes_in([txt])
            if need_numbers:
                free_chunks.append(txt)

    ccy_pools: list[_PoolIndex] = []
    if not (deadline and time.monotonic() >= deadline):
        for ccy, vals in ccy_buckets.items():
            if deadline and time.monotonic() >= deadline:
                break
            # Skip cross-column ccy_pool when only 1 SQL column contributed (col_pools already holds it)
            if len(vals) >= 2 and ccy_sources.get(ccy, 0) >= 2:
                ccy_pools.append(_PoolIndex.build(ccy, vals, allow_k_sum=True))
    return _EvidencePools(
        haystack="",
        col_pools=col_pools,
        ccy_pools=ccy_pools,
        count_diffs=count_diffs,
        profile_totals=profile_totals,
        pct_groups=pct_groups,
        row_ratios=row_ratios,
        seen_currencies=seen_currencies,
        free_chunks=free_chunks,
    )


_ADJ_PRE_RX = re.compile(r"(?:(CA|US|C|U)\$[ \t]*|(CAD|USD|EUR|GBP|AUD|CHF)[ \t]+)$", re.I)
_ADJ_SUF_RX = re.compile(r"^[ \t]*(CAD|USD|EUR|GBP|AUD|CHF)\b", re.I)


def _token_adjacent_currency(token: str, answer_text: str) -> Optional[str]:
    """Return the explicit ISO currency adjacent to ``token`` in ``answer_text`` when
    unambiguous (e.g. ``CAD 1,234.56`` or ``1,234.56 USD``), else None (zero dynamic regex)."""
    if not answer_text or not token:
        return None
    found: set[str] = set()
    tlen = len(token)
    alen = len(answer_text)
    start = 0
    while True:
        pos = answer_text.find(token, start)
        if pos < 0:
            break
        end = pos + tlen
        start = end
        if pos > 0 and answer_text[pos - 1] in "0123456789.,-":
            continue
        if end < alen:
            nxt = answer_text[end]
            if nxt in "0123456789" or (nxt in ".," and end + 1 < alen and answer_text[end + 1] in "0123456789"):
                continue
        sm = _ADJ_SUF_RX.match(answer_text[end:end + 8])
        if sm:
            found.add(sm.group(1).upper())
            continue
        pm = _ADJ_PRE_RX.search(answer_text[max(0, pos - 8):pos])
        if pm:
            if pm.group(2):
                found.add(pm.group(2).upper())
            elif pm.group(1):
                g1 = pm.group(1).upper()
                found.add("CAD" if g1 in ("CA", "C") else "USD")
    return next(iter(found)) if len(found) == 1 else None


def _pool_matches_ccy(pool_bkey: str, tok_ccy: Optional[str], multi_ccy: bool) -> bool:
    """True when ``pool_bkey`` is currency-compatible with ``tok_ccy``."""
    if tok_ccy is None:
        return True
    if pool_bkey in _ISO_CCY:
        return pool_bkey == tok_ccy
    # Untagged pool only matches an explicitly currency-labeled token when session is single-currency
    return not multi_ccy


def _matches_single_rounding(
    target: Decimal, dec_places: int, pool: _PoolIndex
) -> bool:
    """Match ONLY true higher-precision rounding of a single verified value with the SAME sign.
    Never accepts 1-cent typos on 2-decimal values (100.00 -> 100.01) or sign flips (-500 -> +500)."""
    if dec_places >= 2:
        if not pool.over2_vals:
            return False
        q = Decimal(1).scaleb(-dec_places)
        tol = Decimal("0.51") * q
        for v in pool.over2_vals:
            if (v >= 0) != (target >= 0):
                continue
            if _has_over_n_decimals(v, dec_places) and abs(v - target) <= tol:
                return True
        return False
    if dec_places == 1:
        if not pool.frac_vals:
            return False
        for v in pool.frac_vals:
            if (v >= 0) != (target >= 0):
                continue
            if _has_over_n_decimals(v, 1) and abs(v - target) <= Decimal("0.051"):
                return True
        return False
    # Integer target >= 100 rounded from a fractional verified value (same sign)
    if abs(target) >= Decimal(100) and pool.frac_vals:
        for v in pool.frac_vals:
            if (v >= 0) != (target >= 0):
                continue
            if abs(v - target) <= Decimal("0.501"):
                return True
    return False


def _matches_signed_diff(target: Decimal, pool: _PoolIndex, tol: Decimal = _DERIVED_TOL) -> bool:
    """O(N) signed difference ``a - b == target`` (within ``tol``) over same-sign operands
    only (never subtracts a negative credit memo from a positive amount to inflate totals)."""
    if len(pool.values) < 2:
        return False
    if abs(target) > (pool.max_val - pool.min_val) + tol:
        return False
    tc = _to_cents(target)
    tol_c = max(1, _to_cents(tol))
    cmap = pool.cents_map
    for c, b_list in cmap.items():
        b = b_list[0]
        for delta in range(-tol_c, tol_c + 1):
            need = c + tc + delta
            a_list = cmap.get(need)
            if not a_list:
                continue
            if need == c and len(a_list) < 2:
                continue
            a = a_list[1] if need == c else a_list[0]
            if (a > 0 and b < 0) or (a < 0 and b > 0):
                continue
            if abs((a - b) - target) <= tol:
                return True
    return False


def _matches_signed_pair_sum(target: Decimal, pool: _PoolIndex, tol: Decimal = _DERIVED_TOL) -> bool:
    """O(N) signed pair sum ``a + b == target`` (or ``-(a + b) == target`` ONLY when all values
    in ``pool`` are negative, e.g. summing two negative payment rows for a positive total paid)."""
    if len(pool.values) < 2:
        return False
    targets = [target]
    if pool.all_neg and target > 0:
        targets.append(-target)
    tol_c = max(1, _to_cents(tol))
    cmap = pool.cents_map
    lo = 2 * pool.min_val - tol
    hi = 2 * pool.max_val + tol
    for tgt in targets:
        if tgt < lo or tgt > hi:
            continue
        tc = _to_cents(tgt)
        for c, a_list in cmap.items():
            a = a_list[0]
            for delta in range(-tol_c, tol_c + 1):
                rem = tc - c + delta
                b_list = cmap.get(rem)
                if not b_list:
                    continue
                if rem == c and len(a_list) < 2:
                    continue
                b = a_list[1] if rem == c else b_list[0]
                if abs((a + b) - tgt) <= tol:
                    return True
    return False


def _matches_signed_k_sum(
    target: Decimal,
    pool: _PoolIndex,
    budget: list[int],
    deadline: float,
    tol: Decimal = _DERIVED_TOL,
) -> bool:
    """Bounded signed k=3..8 sum over same-sign values in ``pool`` with global node budget
    and wall-clock deadline. Never mixes positive and negative signs via abs()."""
    if not pool.allow_k_sum or len(pool.values) < 3 or budget[0] <= 0:
        return False
    if deadline and time.monotonic() >= deadline:
        return False
    # Fast O(1) upper-bound prune before allocating/sorting candidates
    if target > 0:
        max_mag = -pool.min_val if pool.all_neg else pool.max_val
        if max_mag <= 0 or target > max_mag * _MAX_SUM_K + tol:
            return False
    elif target < 0:
        max_mag = -pool.min_val
        if max_mag <= 0 or (-target) > max_mag * _MAX_SUM_K + tol:
            return False
    else:
        return False
    # Choose same-sign candidates matching target's sign (or all-negative pool for positive total)
    if target > 0:
        if pool.all_neg:
            cands = [-v for v in pool.values if v < 0 and -v < target + tol]
        else:
            cands = [v for v in pool.values if v > 0 and v < target + tol]
        abs_t = target
    elif target < 0:
        cands = [-v for v in pool.values if v < 0 and -v < (-target) + tol]
        abs_t = -target
    else:
        return False
    if len(cands) < 3:
        return False

    capped: list[Decimal] = []
    seen_c: Counter[int] = Counter()
    for v in sorted(cands, reverse=True):
        c = _to_cents(v)
        if seen_c[c] >= _MAX_SUM_K:
            continue
        seen_c[c] += 1
        capped.append(v)
        if len(capped) >= _MAX_DFS_CANDIDATES:
            break
    n = len(capped)
    suffix = [Decimal(0)] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + capped[i]
    if suffix[0] + tol < abs_t:
        return False

    def dfs(idx: int, count: int, acc: Decimal) -> bool:
        if count >= 3 and abs(acc - abs_t) <= tol:
            return True
        if count >= _MAX_SUM_K or idx >= n or budget[0] <= 0:
            return False
        if (budget[0] & 63) == 0 and deadline and time.monotonic() >= deadline:
            budget[0] = 0
            return False
        if acc + suffix[idx] + tol < abs_t:
            return False
        for i in range(idx, n):
            nxt = acc + capped[i]
            if nxt > abs_t + tol:
                continue
            budget[0] -= 1
            if budget[0] <= 0:
                return False
            if dfs(i + 1, count + 1, nxt):
                return True
        return False

    return dfs(0, 0, Decimal(0))


def _check_pools_for_number(
    target: Decimal,
    dec_places: int,
    tok_ccy: Optional[str],
    multi_ccy: bool,
    pools: Sequence[_PoolIndex],
    dfs_budget: list[int],
    deadline: float,
) -> bool:
    """Check signed rounding, column sum, pair diff, pair sum, and k-sum across ``pools``."""
    # 1. Single-value rounding (>N decimals -> N decimals, same sign)
    for pool in pools:
        if not _pool_matches_ccy(pool.bkey, tok_ccy, multi_ccy):
            continue
        if _matches_single_rounding(target, dec_places, pool):
            return True

    # 2. Signed full column / pool sum (allow -signed_sum ONLY when all values are negative)
    for pool in pools:
        if len(pool.values) < 2 or not _pool_matches_ccy(pool.bkey, tok_ccy, multi_ccy):
            continue
        if abs(pool.signed_sum - target) <= _DERIVED_TOL:
            return True
        if pool.all_neg and target > 0 and abs((-pool.signed_sum) - target) <= _DERIVED_TOL:
            return True

    # 3. Fast O(N) signed pair difference (a - b) and pair sum (a + b)
    for pool in pools:
        if len(pool.values) < 2 or not _pool_matches_ccy(pool.bkey, tok_ccy, multi_ccy):
            continue
        if _matches_signed_diff(target, pool) or _matches_signed_pair_sum(target, pool):
            return True

    # 4. Bounded signed k=3..8 sum
    for pool in pools:
        if dfs_budget[0] <= 0 or (deadline and time.monotonic() >= deadline):
            break
        if not _pool_matches_ccy(pool.bkey, tok_ccy, multi_ccy):
            continue
        if _matches_signed_k_sum(target, pool, dfs_budget, deadline):
            return True

    return False


def _is_derived_structured(
    token: str,
    pools: _EvidencePools,
    answer_text: str,
    dfs_budget: list[int],
    deadline: float,
) -> bool:
    """Verify ``token`` against structured SQL & package pools only (never scans free text)."""
    try:
        target = Decimal(token.replace(",", ""))
    except InvalidOperation:
        return False
    if not target.is_finite():
        return False
    dec_places = len(token.partition(".")[2])
    is_pct = bool(answer_text and re.search(re.escape(token) + r"\s*%", answer_text))
    tok_ccy = _token_adjacent_currency(token, answer_text)
    multi_ccy = len(pools.seen_currencies) > 1

    # 0. Dedicated per-result count difference (profile.rows - len(rows), e.g. 1,780 - 68 = 1,712)
    if tok_ccy is None and not is_pct and target in pools.count_diffs:
        return True

    # 0b. Profile currency-sum rounding (>2 decimals -> 2 decimals, same sign)
    if dec_places >= 2:
        q = Decimal(1).scaleb(-dec_places)
        rtol = Decimal("0.51") * q
        for pbkey, pval in pools.profile_totals:
            if not _pool_matches_ccy(pbkey, tok_ccy, multi_ccy):
                continue
            if (pval >= 0) == (target >= 0) and _has_over_n_decimals(pval, dec_places)                     and abs(pval - target) <= rtol:
                return True

    # Percentage tokens (explicitly followed by '%') may ONLY match pct_groups (100 * num / denom)
    # or single-value rounding of a fractional value — NEVER raw qty/amount sums or diffs!
    if is_pct:
        for pool in (*pools.col_pools, *pools.ccy_pools):
            if not _pool_matches_ccy(pool.bkey, tok_ccy, multi_ccy):
                continue
            if _matches_single_rounding(target, dec_places, pool):
                return True
        if target > 0 and target <= Decimal(1000):
            ptol = (
                Decimal("0.51") if dec_places == 0
                else Decimal("0.051") if dec_places == 1
                else Decimal("0.0051")
            )
            ft = float(target)
            fptol = float(ptol) * 1.15
            for pbkey, numerators, denoms in pools.pct_groups:
                if deadline and time.monotonic() >= deadline:
                    break
                if not _pool_matches_ccy(pbkey, tok_ccy, multi_ccy):
                    continue
                for denom in denoms:
                    if denom <= 0:
                        continue
                    fd = float(denom)
                    for num in numerators:
                        if num <= 0 or num > denom:
                            continue
                        if abs((100.0 * float(num) / fd) - ft) <= fptol:
                            if abs((Decimal(100) * num / denom) - target) <= ptol:
                                return True
        return False

    # 1. Column pools (per table/column/currency)
    if _check_pools_for_number(
        target, dec_places, tok_ccy, multi_ccy, pools.col_pools, dfs_budget, deadline
    ):
        return True

    # 2. Cross-table same-ISO-currency pools (e.g. USD rows across two tables)
    if _check_pools_for_number(
        target, dec_places, tok_ccy, multi_ccy, pools.ccy_pools, dfs_budget, deadline
    ):
        return True

    # 3. Scoped same-row ratio / column average (ONLY for decimal targets, O(rows))
    if dec_places >= 1 and pools.row_ratios:
        rtol = Decimal("0.051") if dec_places == 1 else Decimal("0.0051")
        ft = float(target)
        frtol = float(rtol) * 1.15
        for rbkey, a, b in pools.row_ratios:
            if deadline and time.monotonic() >= deadline:
                break
            if not _pool_matches_ccy(rbkey, tok_ccy, multi_ccy):
                continue
            if (a >= 0) != (target >= 0) or b <= 0:
                continue
            if abs((float(a) / float(b)) - ft) <= frtol:
                if abs((a / b) - target) <= rtol:
                    return True

    return False


def _ensure_free_pools(pools: _EvidencePools) -> list[_PoolIndex]:
    """Lazily build free-text pools ONCE when structured pools fail to match a token.
    When multiple currencies exist in the session, untagged bare ``$`` free-text numbers
    are NOT placed in a summable pool so CAD and USD can never mix."""
    if pools.free_pools is not None:
        return pools.free_pools
    if not pools.free_chunks:
        pools.free_pools = []
        return pools.free_pools
    raw_buckets: dict[str, list[Decimal]] = {}
    _extract_free_numbers("\n".join(pools.free_chunks), raw_buckets, pools.seen_currencies)
    multi_ccy = len(pools.seen_currencies) > 1
    built: list[_PoolIndex] = []
    for bkey, vals in raw_buckets.items():
        if not vals:
            continue
        if bkey == "*" and multi_ccy:
            # Never sum or diff untagged bare '$' free-text amounts in a multi-currency session
            continue
        # Only allow k=3..8 DFS on explicit ISO currency buckets (never untagged free-text '*')
        built.append(_PoolIndex.build(bkey, vals, allow_k_sum=(bkey in _ISO_CCY)))
    pools.free_pools = built
    return built


def _is_derived_free_text(
    token: str,
    pools: _EvidencePools,
    answer_text: str,
    dfs_budget: list[int],
    deadline: float,
) -> bool:
    """Check ONLY free-text pools (never re-runs SQL col_pools)."""
    is_pct = bool(answer_text and re.search(re.escape(token) + r"\s*%", answer_text))
    if is_pct:
        return False
    free_pools = _ensure_free_pools(pools)
    if not free_pools:
        return False
    try:
        target = Decimal(token.replace(",", ""))
    except InvalidOperation:
        return False
    if not target.is_finite():
        return False
    dec_places = len(token.partition(".")[2])
    tok_ccy = _token_adjacent_currency(token, answer_text)
    multi_ccy = len(pools.seen_currencies) > 1
    return _check_pools_for_number(
        target, dec_places, tok_ccy, multi_ccy, free_pools, dfs_budget, deadline
    )


_ISO_DAY_RX = re.compile(r"\b((?:19|20)\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_AS_OF_DATE_KEYS = frozenset({"as_of", "data_as_of", "as_of_date", "as_of_at", "snapshot_date"})
_LIST_COUNT_PATTERNS: dict[str, re.Pattern[str]] = {
    "pos": re.compile(r"\b(?:pos?|purchase\s+orders?|orders?)\b", re.I),
    "purchase_orders": re.compile(r"\b(?:pos?|purchase\s+orders?|orders?)\b", re.I),
    "lines": re.compile(r"\b(?:lines?|line\s+items?)\b", re.I),
    "receipts": re.compile(r"\b(?:receipts?|receivings?)\b", re.I),
    "receipt_lines": re.compile(r"\b(?:receipt\s+lines?|receipts?|lines?)\b", re.I),
    "supplier_invoices": re.compile(r"\b(?:supplier\s+invoices?|invoices?|ap\s+invoices?|bills?)\b", re.I),
    "freight_bills": re.compile(r"\b(?:freight\s+bills?|freight|bills?|invoices?)\b", re.I),
    "carrier_broker_ap_invoices": re.compile(r"\b(?:freight|carrier|broker|ap\s+invoices?|bills?|invoices?)\b", re.I),
    "po_events": re.compile(r"\b(?:events?|steps?|updates?|milestones?)\b", re.I),
    "emails": re.compile(r"\b(?:emails?|messages?|threads?|mails?)\b", re.I),
    "teams_messages": re.compile(r"\b(?:teams\s+messages?|messages?|chats?)\b", re.I),
    "attachments": re.compile(r"\b(?:attachments?|files?)\b", re.I),
    "documents": re.compile(r"\b(?:documents?|docs?|files?)\b", re.I),
    "items": re.compile(r"\b(?:items?|skus?|products?)\b", re.I),
    "runs": re.compile(r"\b(?:runs?|batches?|jobs?|production\s+runs?)\b", re.I),
    "steps": re.compile(r"\b(?:steps?|stages?|milestones?)\b", re.I),
    "updates": re.compile(r"\b(?:updates?|notes?|entries?)\b", re.I),
    "customers": re.compile(r"\b(?:customers?|accounts?|clients?)\b", re.I),
    "suppliers": re.compile(r"\b(?:suppliers?|vendors?)\b", re.I),
    "shipments": re.compile(r"\b(?:shipments?|deliveries?)\b", re.I),
    "quotes": re.compile(r"\b(?:quotes?|quotations?)\b", re.I),
    "products": re.compile(r"\b(?:products?|items?|skus?)\b", re.I),
    "projects": re.compile(r"\b(?:projects?)\b", re.I),
    "open_tasks": re.compile(r"\b(?:open\s+tasks?|tasks?)\b", re.I),
    "matters": re.compile(r"\b(?:matters?|issues?|cases?)\b", re.I),
}
_LIST_COUNT_KEYS = frozenset(_LIST_COUNT_PATTERNS)


def _is_currency_or_pct_token(token: str, answer_text: str) -> bool:
    """True when ``token`` appears in ``answer_text`` as a percentage or currency figure."""
    if not answer_text:
        return False
    esc = re.escape(token)
    if re.search(r"(?<!\d)" + esc + r"\s*%", answer_text):
        return True
    if re.search(r"(?:CA|US|C|U)?\$\s*" + esc + r"(?!\d)", answer_text):
        return True
    if _token_adjacent_currency(token, answer_text):
        return True
    return False


def _extract_iso_dates(text: str) -> list[Any]:
    import datetime as _dt
    out: list[_dt.date] = []
    for y, mo, d in _ISO_DAY_RX.findall(text):
        try:
            out.append(_dt.date(int(y), int(mo), int(d)))
        except ValueError:
            pass
    return out


def _collect_read_date_diffs_and_list_counts(
    events: Sequence[Mapping[str, Any]],
) -> tuple[set[int], dict[str, set[int]]]:
    """Collect valid day differences (only against anchor dates like today/as_of, or
    between two dates within the SAME record/dict — never an arbitrary cross-record
    product) and structured list lengths keyed by field name."""
    import datetime as _dt
    from zoneinfo import ZoneInfo

    day_diffs: set[int] = set()
    list_counts: dict[str, set[int]] = {}
    today = _dt.datetime.now(ZoneInfo("America/New_York")).date()
    global_anchors: set[_dt.date] = {today, today - _dt.timedelta(days=1)}

    def _add_diff(d1: _dt.date, d2: _dt.date) -> None:
        diff = abs((d1 - d2).days)
        if 0 < diff <= 5000:
            day_diffs.add(diff)

    def _walk(val: Any, result_anchors: set[_dt.date], depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(val, Mapping):
            # SQL result rows (cells list): dates within one row can be diffed against
            # each other or against anchor dates, never across different rows.
            if isinstance(val.get("cells"), list):
                row_dates: set[_dt.date] = set()
                for cell in val["cells"][:60]:
                    s = _plain_cell_str(cell)
                    if s:
                        row_dates.update(_extract_iso_dates(s))
                for d in row_dates:
                    for anc in result_anchors:
                        _add_diff(d, anc)
                rlist = sorted(row_dates)
                for i, d1 in enumerate(rlist):
                    for d2 in rlist[i + 1:]:
                        _add_diff(d1, d2)
                return

            local_dates: set[_dt.date] = set()
            for k, v in val.items():
                if k in _SKIP_TEXT_KEYS:
                    continue
                if k in _LIST_COUNT_KEYS and isinstance(v, list) and v:
                    list_counts.setdefault(k, set()).add(len(v))
                if isinstance(v, str):
                    found = _extract_iso_dates(v)
                    if found:
                        local_dates.update(found)
                        if k in _AS_OF_DATE_KEYS:
                            result_anchors.update(found)
                elif isinstance(v, Mapping) and "untrusted_text" in v and isinstance(v.get("untrusted_text"), str):
                    local_dates.update(_extract_iso_dates(v["untrusted_text"]))
                elif isinstance(v, (Mapping, list)):
                    _walk(v, result_anchors, depth + 1)
            for d in local_dates:
                for anc in result_anchors:
                    _add_diff(d, anc)
            llist = sorted(local_dates)
            for i, d1 in enumerate(llist):
                for d2 in llist[i + 1:]:
                    _add_diff(d1, d2)
        elif isinstance(val, list):
            for item in val[:200]:
                _walk(item, result_anchors, depth + 1)

    for ev in events:
        if ev.get("type") != "tool_call" or ev.get("is_error"):
            continue
        got = _parsed(ev.get("result"))
        if isinstance(got, Mapping) and not got.get("error"):
            result_anchors = set(global_anchors)
            for ak in _AS_OF_DATE_KEYS:
                av = got.get(ak)
                if isinstance(av, str):
                    result_anchors.update(_extract_iso_dates(av))
            _walk(got, result_anchors)
    return day_diffs, list_counts


def _plain_cell_str(cell: Any) -> str:
    if isinstance(cell, str):
        return cell
    if isinstance(cell, Mapping) and isinstance(cell.get("untrusted_text"), str):
        return cell["untrusted_text"]
    return ""


def _is_list_count(token: str, list_counts: Mapping[str, set[int]], answer_text: str) -> bool:
    """True when integer ``token`` matches the length of a structured list returned by the
    session AND sits in a matching non-currency, non-percentage integer count context."""
    if not token.isdigit() or not list_counts or not answer_text:
        return False
    if _is_currency_or_pct_token(token, answer_text):
        return False
    n = int(token)
    matching_keys = [k for k, vals in list_counts.items() if n in vals]
    if not matching_keys:
        return False
    for m in re.finditer(r"(?<!\d)" + re.escape(token) + r"(?!\d)", answer_text):
        lo = max(0, m.start() - 28)
        hi = min(len(answer_text), m.end() + 28)
        window = answer_text[lo:hi]
        for k in matching_keys:
            pat = _LIST_COUNT_PATTERNS.get(k)
            if pat is not None and pat.search(window):
                return True
    return False


def _is_date_diff_days(token: str, day_diffs: set[int], answer_text: str) -> bool:
    """True when integer ``token`` sits immediately adjacent to explicit day wording
    (``days``, ``d late``, ``days overdue``, ``days_late=N``, never bare ``open``) in
    non-currency, non-percentage context and equals an anchor or same-record date diff."""
    if not token.isdigit() or not day_diffs or not answer_text:
        return False
    if _is_currency_or_pct_token(token, answer_text):
        return False
    n = int(token)
    if n not in day_diffs:
        return False
    esc = re.escape(token)
    after_day = re.compile(
        r"(?<!\d)" + esc
        + r"(?:[ \t-]+(?:calendar[ \t]+|business[ \t]+)?(?:days?\b|d\b(?=[ \t]+(?:late|overdue|past|ago|old)\b)))",
        re.I,
    )
    before_day = re.compile(
        r"(?:\bdays?(?:[ \t]+(?:late|overdue|past|ago|old|waiting|elapsed|behind|ahead|early|remaining|left))?"
        r"|\bdays_(?:late|overdue|old|open))\s*[:=]?\s*" + esc + r"(?!\d)",
        re.I,
    )
    return bool(after_day.search(answer_text) or before_day.search(answer_text))


def resolve_derived(
    untraced: Sequence[str],
    events: Sequence[Mapping[str, Any]],
    asked: Sequence[str] = (),
    files: Sequence[str] = (),
    *,
    answer_text: str = "",
    budget_seconds: float = _DERIVED_BUDGET_S,
) -> tuple[list[str], list[str]]:
    """Deterministically verify untraced tokens against the session's reads within a strict
    wall-clock budget (default 10 ms): returns ``(still_untraced, resolved_derived)``.

    A token is resolved as TRACED when it is:
    - a record code (e.g. ``PO-10001``, ``ITEM-1234``) literally appearing as a bounded token
      or prefix inside any read SQL cell, email, snippet, or attachment (with Unicode
      hyphen/dash normalization); OR
    - a derived figure equal (within ±0.02 rounding tolerance) to:
      * the signed sum of 2–8 verified same-column or same-currency figures (or full column sum),
      * the signed difference of 2 verified same-column or same-currency figures (``a - b``),
      * a per-result row-count difference (``profile.rows - len(rows)``),
      * a percentage (explicitly followed by ``%``) of a column sum, profile total, or row count,
      * a same-row ratio or column average (for decimal targets), or
      * a higher-precision verified value rounded to fewer decimal places with the same sign.

    Cross-currency sums (e.g. CAD + USD), mixed-sign absolute sums, 1-cent typos on 2-decimal
    values, and arbitrary row-to-row percentages are NEVER accepted.
    """
    if not untraced:
        return [], []
    cleaned_tokens = [str(tok or "").strip() for tok in untraced if str(tok or "").strip()]
    if not cleaned_tokens:
        return [], []

    deadline = (time.monotonic() + budget_seconds) if budget_seconds > 0 else 0.0
    # Reconstruct surrounding code when a Unicode dash split off a numeric suffix (e.g. ITEM\u20111234)
    norm_answer = _norm_dashes(answer_text) if answer_text else ""
    code_wrappers: dict[str, list[str]] = {}
    if norm_answer and norm_answer != answer_text:
        for t in cleaned_tokens:
            if t.isdigit() and len(t) >= 3:
                found_codes = re.findall(
                    r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9/-]*-" + re.escape(t) + r")(?![A-Za-z0-9])",
                    norm_answer,
                )
                if found_codes:
                    code_wrappers[t] = [c.lower() for c in dict.fromkeys(found_codes)]

    code_needles: dict[str, re.Pattern[str]] = {}
    for t in cleaned_tokens:
        if re.search(r"[A-Za-z]", t):
            norm = _norm_dashes(t).lower()
            code_needles[t] = re.compile(r"(?<![a-z0-9])" + re.escape(norm) + r"(?![a-z0-9])")
        elif t in code_wrappers:
            alts = "|".join(re.escape(cw) for cw in code_wrappers[t])
            code_needles[t] = re.compile(r"(?<![a-z0-9])(?:" + alts + r")(?![a-z0-9])")

    need_text = bool(code_needles)
    need_numbers = any(
        bool(_NUM_TOKEN_RX.fullmatch(t) or _UNIT_NUM_RX.match(t)) for t in cleaned_tokens
    )
    need_ratios = any(
        "." in t and not (answer_text and re.search(re.escape(t) + r"\s*%", answer_text))
        for t in cleaned_tokens
        if _NUM_TOKEN_RX.fullmatch(t) or _UNIT_NUM_RX.match(t)
    )
    found_codes: set[str] = set()
    pools = _collect_evidence_pools(
        events, asked, files,
        need_text=need_text, need_numbers=need_numbers, need_ratios=need_ratios,
        code_needles=code_needles, found_codes=found_codes, deadline=deadline,
    )
    dfs_budget = [_MAX_TOTAL_DFS_NODES]
    day_diffs: Optional[set[int]] = None
    list_counts: Optional[dict[str, set[int]]] = None

    remaining: list[str] = []
    resolved: list[str] = []
    for raw in cleaned_tokens:
        if raw in found_codes:
            resolved.append(raw)
            continue
        if deadline and time.monotonic() >= deadline:
            remaining.append(raw)
            continue
        matched = False
        if re.search(r"[A-Za-z]", raw):
            u = _UNIT_NUM_RX.match(raw)
            if u:
                num_part = u.group(1)
                if _is_derived_structured(num_part, pools, answer_text, dfs_budget, deadline):
                    matched = True
                elif _is_derived_free_text(num_part, pools, answer_text, dfs_budget, deadline):
                    matched = True
        elif _NUM_TOKEN_RX.fullmatch(raw):
            if _is_derived_structured(raw, pools, answer_text, dfs_budget, deadline):
                matched = True
            elif _is_derived_free_text(raw, pools, answer_text, dfs_budget, deadline):
                matched = True
            elif raw.isdigit():
                if day_diffs is None:
                    day_diffs, list_counts = _collect_read_date_diffs_and_list_counts(events)
                if list_counts and _is_list_count(raw, list_counts, answer_text):
                    matched = True
                elif day_diffs and _is_date_diff_days(raw, day_diffs, answer_text):
                    matched = True
        if matched:
            resolved.append(raw)
        else:
            remaining.append(raw)
    return remaining, resolved


def filter_untraced(
    rendered: Any,
    events: Sequence[Mapping[str, Any]],
    asked: Sequence[str] = (),
    files: Sequence[str] = (),
    *,
    answer_text: Optional[str] = None,
) -> Any:
    """Return ``rendered`` (an ``ask_refs.Rendered``) with deterministically verified
    derived arithmetic figures and literal read-snippet record codes removed from
    ``rendered.untraced`` (and counted in ``rendered.working``)."""
    if not getattr(rendered, "untraced", None):
        return rendered
    remaining, resolved = resolve_derived(
        rendered.untraced,
        events,
        asked,
        files,
        answer_text=rendered.text if answer_text is None else answer_text,
    )
    if not resolved:
        return rendered
    extra_working = [f"{r} (derived/traced from session reads)" for r in resolved]
    return replace(rendered, untraced=remaining, working=[*rendered.working, *extra_working])

def with_trace(got: Inspection, traced: int, untraced: Sequence[str]) -> Inspection:
    """``got`` with the figure trace of the shown answer: ``traced`` figures tied to the
    rows read (the host's own working), ``untraced`` ones no read holds. An answer with no
    measure is still checked this far (status ``partial``); none of either: as it was."""
    checks = list(got.checks)
    if traced:
        checks.append(Check("trace", True, f"{_count(traced, 'figure')} tied to the rows read",
                            f"{_count(traced, 'printed figure')} recomputed from the rows "
                            "read (see each under the answer)"))
    if untraced:
        shown = ", ".join(str(u) for u in untraced)   # every one named, none cut
        checks.append(Check("trace", False,
                            f"{_count(len(untraced), 'figure')} not tied to any read ({shown})",
                            f"not in any result read: {', '.join(map(str, untraced))}"))
    if checks == got.checks:
        return got
    status = got.status
    if status == "not_checked":
        status = "partial"
    elif status == "agrees" and untraced:
        status = "partial"
    return Inspection(status, checks, got.seconds, None if status != "not_checked" else got.why)


def _rows(got: Mapping[str, Any]) -> tuple[list[str], list[list[Any]]]:
    cols = [str(c) for c in got.get("columns") or ()]
    rows = [[_value(c) for c in (r.get("cells") if isinstance(r, Mapping) else r) or ()]
            for r in got.get("rows") or ()]
    return cols, rows


def _money(d: Decimal) -> str:
    """A figure as the check says it: to the cent when it has cents, else whole."""
    q = d.quantize(CENT)
    return f"{q:,.2f}" if q != q.to_integral_value() else f"{q:,.0f}"


def _count(n: int, one: str, many: Optional[str] = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def joined_sql(first: str, second: str, keys: int) -> str:
    """One statement: the measure's rows (``first``) and its second path's (``second``) joined
    part by part on their ``keys`` leading columns (the breakdown and the currency, NULL
    matching NULL), summed per currency (the last key; the whole when ``keys`` is 0 or the
    measure has no currency), with how many parts differ."""
    names = [f"k{i}" for i in range(keys)]
    cols = ", ".join(names + ["value", "row_count", "unread_cells"])
    on = " AND ".join(
        f"coalesce(a.{k}::text, '__PLX_NULL__') = coalesce(b.{k}::text, '__PLX_NULL__')"
        for k in names) or "true"
    per = f"coalesce(a.{names[-1]}, b.{names[-1]})::text" if names else "NULL::text"
    return (f"WITH a({cols}) AS ({first}), b({cols}) AS ({second}) "
            f"SELECT {per} AS per, sum(a.value) AS first, sum(b.value) AS second, "
            f"sum(a.row_count) AS first_rows, sum(b.row_count) AS second_rows, "
            f"sum(a.unread_cells) AS unread, "
            f"count(*) FILTER (WHERE a.value IS DISTINCT FROM b.value) AS parts_differ, "
            f"count(*) AS parts FROM a FULL JOIN b ON {on} GROUP BY 1 ORDER BY 1")


def totals_sql(first: str, keys: int) -> str:
    """The measure's own rows summed per currency (no second path to join)."""
    names = [f"k{i}" for i in range(keys)]
    cols = ", ".join(names + ["value", "row_count", "unread_cells"])
    per = f"a.{names[-1]}::text" if names else "NULL::text"
    return (f"WITH a({cols}) AS ({first}) SELECT {per} AS per, sum(a.value) AS first, "
            f"NULL::numeric AS second, sum(a.row_count) AS first_rows, NULL::bigint AS "
            f"second_rows, sum(a.unread_cells) AS unread, 0 AS parts_differ, count(*) AS parts "
            f"FROM a GROUP BY 1 ORDER BY 1")


def _keys(args: Mapping[str, Any], got: Mapping[str, Any]) -> Optional[int]:
    """How many key columns lead the measure's rows (its breakdown and currency): the
    columns before ``value``; None when the rows are not a plain measure's (a comparison,
    a rate, a forecast)."""
    cols = [str(c) for c in got.get("columns") or ()]
    if "value" not in cols or "row_count" not in cols or "unread_cells" not in cols:
        return None
    k = cols.index("value")
    if cols[k + 1:k + 3] != ["row_count", "unread_cells"]:
        return None   # a rate: its parts sit between value and row_count
    return k


def _current_of(args: Mapping[str, Any], got: Mapping[str, Any]
                ) -> tuple[dict, Optional[int], Optional[dict[str, Decimal]]]:
    """A comparison call (``compare``/``against``, one breakdown or none, not by week or
    month): (the same call for its current period alone, its key count, the comparison's
    current figure per currency summed from its rows). The rows must be whole (a cut result
    is not summed: (args, None, None)). Anything else: (args, None, None)."""
    from operating import measures
    if not (args.get("compare") or args.get("against")) or any(
            args.get(k) for k in ("why", "unusual", "forecast")):
        return dict(args), None, None
    by = args.get("by")
    if isinstance(by, (list, tuple)) or by in measures.TIME_DIMENSIONS:
        return dict(args), None, None
    m = measures.measures().get(args.get("measure")) or {}
    cols, rows = _rows(got)
    if "current" not in cols or got.get("truncated") or measures.is_rate(m):
        return dict(args), None, None
    per = m.get("per") or ""
    at = cols.index("current")
    pi = cols.index(per) if per and per in cols else None
    current: dict[str, Decimal] = {}
    for r in rows:
        v = _decimal(r[at])
        if v is None:
            continue
        k = str(r[pi]) if pi is not None and r[pi] is not None else ""
        current[k] = current.get(k, Decimal(0)) + v
    alone = {k: v for k, v in args.items() if k not in ("compare", "against")}
    return alone, (1 if by else 0) + (1 if per else 0), current


def _cross_currency_printed(answer: str, totals: Mapping[str, Decimal]) -> Optional[str]:
    """The sum across currencies when the answer prints it (to the cent, or the whole
    amount with thousands separators): a figure that adds CAD and USD."""
    if len(totals) < 2:
        return None
    whole = sum(totals.values(), Decimal(0))
    forms = {f"{whole.quantize(CENT):,.2f}", f"{whole.quantize(CENT):.2f}"}
    if abs(whole) >= 1000:
        forms.add(f"{whole.quantize(Decimal(1)):,.0f}")
    text = answer or ""
    for f in forms:
        if re.search(r"(?<![\d.,])" + re.escape(f) + r"(?![\d]|[.,]\d)", text):
            return f
    return None


def _period_check(entry: Mapping[str, Any], name: str) -> Optional[Check]:
    from operating import measures
    period = str(entry.get("period") or "").split(";", 1)[0].strip()   # the window, not its notes
    if not period or period.startswith("now"):
        return Check("period", None, "", f"{name}: a snapshot as it stands now") \
            if period.startswith("now") else None
    m = re.search(r"to (\d{4}-\d{2}-\d{2})|through today", period)
    running = False
    if m and m.group(1):
        running = m.group(1) >= measures.business_today().isoformat()
    elif m:
        running = True
    if running:
        return Check("period", None, "the period is still running (figures to today)",
                     f"{name}: period read {period}; it reaches today, so later records "
                     f"will still change it")
    return Check("period", True, "", f"{name}: period read {period}")


@dataclass
class PreparedMeasure:
    """Answer-independent reconciliation work for one named measure call so it can run
    in the background as soon as the measure tool result arrives (while the model is still
    thinking/writing) and be finalized with the answer's cross-currency check at the end."""
    name: str
    entry: dict[str, Any]
    got: dict[str, Any]
    keys: Optional[int] = None
    compared: Optional[dict[str, Decimal]] = None
    second_view: Optional[str] = None
    whole: bool = True
    checks: list[Check] = field(default_factory=list)
    res: Optional[Mapping[str, Any]] = None
    failed_code: Optional[str] = None
    seconds: float = 0.0


def reconcile_measure(args: Mapping[str, Any], got: Mapping[str, Any],
                      run_sql: Callable[[str], Mapping[str, Any]]) -> PreparedMeasure:
    """Run the second-path SQL reconciliation for a single measure call (depends only on
    the tool call and its result, never on the model's prose)."""
    from operating import measures
    from operating.ontology_tools_identity import ToolError
    from operating.ontology_tools_sql import measure_statement

    started = time.monotonic()
    raw_entry = got.get("measure") if isinstance(got.get("measure"), Mapping) else {}
    entry = {k: _value(v) for k, v in raw_entry.items()}
    name = str(entry.get("name") or args["measure"])
    keys = _keys(args, got)
    compared = None
    run_args: Mapping[str, Any] = args
    if keys is None:
        run_args, keys, compared = _current_of(args, got)
    if keys is None:
        return PreparedMeasure(
            name=name, entry=entry, got=dict(got), keys=None, compared=None,
            whole=False,
            checks=[Check("second_path", None, f"{name} not re-derived (a comparison "
                          "or rate is read once)",
                          f"{name}: {json.dumps(run_args, sort_keys=True)} is not a plain "
                          "measure read; not re-derived")],
            seconds=time.monotonic() - started,
        )
    try:
        first, _ = measure_statement(run_args)
    except (ToolError, KeyError, TypeError, ValueError) as exc:
        return PreparedMeasure(
            name=name, entry=entry, got=dict(got), keys=keys, compared=compared,
            whole=False,
            checks=[Check("second_path", None, f"{name} not re-derived",
                          f"{name}: its statement could not be made again "
                          f"({type(exc).__name__})")],
            seconds=time.monotonic() - started,
        )
    whole = True
    prep_checks: list[Check] = []
    second_view = None
    try:
        second, _ = measures.reconcile_statement(run_args)
        second_view = (measures.measures().get(run_args["measure"]) or {}).get(
            "reconcile", {}).get("view")
        sql = joined_sql(first, second, keys)
    except ToolError as exc:
        whole = False
        sql = totals_sql(first, keys)
        prep_checks.append(Check("second_path", None, "",
                                 f"{name}: not re-derived a second way ({exc.message})"))
    res = run_sql(sql)
    if not isinstance(res, Mapping) or "error" in res:
        err = (res or {}).get("error") if isinstance(res, Mapping) else None
        code = err.get("code") if isinstance(err, Mapping) else "no result"
        return PreparedMeasure(
            name=name, entry=entry, got=dict(got), keys=keys, compared=compared,
            second_view=second_view, whole=whole, checks=prep_checks,
            res=None, failed_code=str(code), seconds=time.monotonic() - started,
        )
    return PreparedMeasure(
        name=name, entry=entry, got=dict(got), keys=keys, compared=compared,
        second_view=second_view, whole=whole, checks=prep_checks,
        res=res, failed_code=None, seconds=time.monotonic() - started,
    )


def inspect(events: Sequence[Mapping[str, Any]], answer: str,
            run_sql: Callable[[str], Mapping[str, Any]], *,
            precomputed: Optional[Mapping[str, PreparedMeasure]] = None) -> Inspection:
    """The inspection of ``answer`` (module doc). ``run_sql``: one ``plx.sql`` statement as
    the session's reader (its result, or ``{"error": ...}``). ``precomputed``: optional
    ``measure_key(args) -> PreparedMeasure`` results already reconciled in the background
    while the model was writing; any remaining measures run concurrently when there are
    several."""
    started = time.monotonic()
    calls = measure_calls(events)
    if not calls:
        return Inspection("not_checked", why="the answer read no named measure",
                          seconds=time.monotonic() - started)
    cached = precomputed or {}
    prepared: dict[int, PreparedMeasure] = {}
    missing: list[tuple[int, dict, dict]] = []
    for idx, (args, got) in enumerate(calls):
        hit = cached.get(measure_key(args))
        if hit is not None:
            prepared[idx] = hit
        else:
            missing.append((idx, args, got))
    if len(missing) == 1:
        idx, args, got = missing[0]
        prepared[idx] = reconcile_measure(args, got, run_sql)
    elif len(missing) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(missing)),
                                thread_name_prefix="ask-inspect") as pool:
            futures = [(idx, pool.submit(reconcile_measure, args, got, run_sql))
                       for idx, args, got in missing]
            for idx, fut in futures:
                prepared[idx] = fut.result()

    checks: list[Check] = []
    bad = False
    whole = True     # every figure re-derived a second way
    for idx in range(len(calls)):
        pm = prepared[idx]
        name, entry, got = pm.name, pm.entry, pm.got
        if not pm.whole:
            whole = False
        checks.extend(pm.checks)
        if pm.failed_code is not None:
            log.warning(json.dumps({"ask_inspect": "read_failed", "code": pm.failed_code}))
            return Inspection("not_checked", checks,
                              time.monotonic() - started,
                              why=f"the check's read of {name} failed ({pm.failed_code})")
        if pm.res is None:
            continue
        cols, rows = _rows(pm.res)
        at = {c: i for i, c in enumerate(cols)}
        totals: dict[str, Decimal] = {}
        every: dict[str, Decimal] = {}   # per currency, a part with none as ""
        n_rows, unread, differ, parts = 0, 0, 0, 0
        per_lines = []
        for r in rows:
            per = r[at["per"]]
            a, b = _decimal(r[at["first"]]), _decimal(r[at["second"]])
            n_rows += int(_decimal(r[at["first_rows"]]) or 0)
            unread += int(_decimal(r[at["unread"]]) or 0)
            differ += int(_decimal(r[at["parts_differ"]]) or 0)
            parts += int(_decimal(r[at["parts"]]) or 0)
            if a is not None:
                every[str(per) if per is not None else ""] = a
            if a is not None and per is not None:
                totals[str(per)] = a
            label = f"{per} " if per is not None else ""
            if pm.second_view is not None:
                same = (a is not None and b is not None and a.quantize(CENT) == b.quantize(CENT))
                per_lines.append(f"{label}{_money(a) if a is not None else 'none'} "
                                 f"{'=' if same else '!='} "
                                 f"{_money(b) if b is not None else 'none'}")
        if pm.compared is not None:
            off = [k for k in set(pm.compared) | set(every)
                   if (pm.compared.get(k) or Decimal(0)).quantize(CENT)
                   != (every.get(k) or Decimal(0)).quantize(CENT)]
            if off:
                bad = True
            checks.append(Check(
                "second_path", not off,
                f"{name}'s comparison does not match the period read alone" if off else "",
                f"{name}: the comparison's current figure "
                + "; ".join(f"{k} {_money(pm.compared.get(k) or Decimal(0))} "
                            f"{'!=' if k in off else '='} {_money(every.get(k) or Decimal(0))}"
                            for k in sorted(set(pm.compared) | set(every)))
                + " (the period read again alone)"))
        if pm.second_view is not None:
            if differ:
                bad = True
                checks.append(Check(
                    "second_path", False,
                    f"{name} does not match a second count from {pm.second_view.replace('_', ' ')}"
                    f" ({_count(differ, 'part')} differ)",
                    f"{name}: measure vs {pm.second_view} per {'part' if (pm.keys or 0) > 1 else 'total'}: "
                    + "; ".join(per_lines) + f" ({differ} of {parts} parts differ)"))
            else:
                checks.append(Check(
                    "second_path", True,
                    f"{name} matches a second count from {pm.second_view.replace('_', ' ')}",
                    f"{name}: measure vs {pm.second_view}: " + "; ".join(per_lines)
                    + f" (all {parts} parts agree)"))
        said = _count(n_rows, "row")
        if unread:
            said += f", {_count(unread, 'row')} with no readable value not counted"
        excluded = [x for x in got.get("excluded") or () if isinstance(x, Mapping)]
        left = [f"{_count(int(_decimal(x.get('n')) or 0), 'row')} "
                f"({_value(x.get('says')) or _value(x.get('parameter'))}) left out"
                for x in excluded if (_decimal(x.get("n")) or 0) > 0]
        checks.append(Check("rows", None if not unread else False,
                            f"{said} counted" + (f"; {'; '.join(left)}" if left else ""),
                            f"{name}: {said}; {parts} part(s)"
                            + (f"; {'; '.join(left)}" if left else "")))
        p = _period_check(entry, name)
        if p is not None:
            checks.append(p)
        if len(totals) > 1:
            mixed = _cross_currency_printed(answer, totals)
            if mixed:
                bad = True
                checks.append(Check("currency", False,
                                    f"the answer adds {' and '.join(totals)} into {mixed}",
                                    f"{name}: {mixed} is the sum of "
                                    + " + ".join(f"{_money(v)} {k}" for k, v in totals.items())
                                    + ": amounts in different currencies are never added"))
            else:
                money = str(entry.get("unit") or "") == "money"
                apart = (" and ".join(totals) if len(totals) <= 3 else
                         f"{len(totals)} {'currencies' if money else 'units'}")
                checks.append(Check("currency", True,
                                    f"{apart} kept apart",
                                    f"{name}: " + "; ".join(f"{_money(v)} {k}"
                                                           for k, v in totals.items())))
    status = "disagrees" if bad else "agrees" if whole else "partial"
    out = Inspection(status, checks, time.monotonic() - started)
    log.info(json.dumps({"ask_inspect": status, "measures": len(calls),
                         "seconds": round(out.seconds, 2)}))
    return out
