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
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP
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
    worked_out: list[str] = field(default_factory=list)   # figures worked out from reads
    not_found: list[str] = field(default_factory=list)    # figures no read holds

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
                "seconds": round(self.seconds, 1), "worked_out": list(self.worked_out),
                "not_found": list(self.not_found)}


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
        items = got.get("items") or got.get("rows") or got.get("runs")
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
        if (got.get("truncated") or bool(got.get("truncated_sections"))
                or got.get("partial") or got.get("pilot_truncated")
                or bool((got.get("summary") or {}).get("pilot_truncated"))):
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
            if (got.get("truncated") or bool(got.get("truncated_sections"))
                    or got.get("partial") or got.get("pilot_truncated")
                    or bool((got.get("summary") or {}).get("pilot_truncated"))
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


def filter_untraced(
    rendered: Any,
    events: Sequence[Mapping[str, Any]],
    asked: Sequence[str] = (),
    files: Sequence[str] = (),
    *,
    answer_text: Optional[str] = None,
) -> Any:
    """Lightweight O(1) pass-through (Wave 28A: heuristic subset-sum DFS removed)."""
    return rendered


_PURE_NUM_RX = re.compile(r"^-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[KkMm]?$")
_FENCE_STRIP_RX = re.compile(r"```.*?```|`[^`\n]+`", re.S)
_TOP1_SQL_RX = re.compile(r"\bORDER\s+BY\b[\s\S]*\bLIMIT\s+1\b(?!\s*,|\d)", re.I)
_ORDER_LIMIT_RX = re.compile(
    r"\bORDER\s+BY\s+(?P<expr>[^;]+?)\bLIMIT\s+\d+\b",
    re.I | re.S,
)
_RECENCY_OR_ID_COL_RX = re.compile(
    r"^(?:[a-z_][a-z0-9_]*\.)?(?:"
    r"[a-z0-9_]*(?:_date|_time|_at|_day|_month|_year|_ts)|"
    r"date|day|month|year|timestamp|created|updated|modified|received|sent|"
    r"id|handle|record_id|object_id|row_num|rn"
    r")$",
    re.I,
)
_GLOBAL_COUNT_SQL_RX = re.compile(r"\b(?:COUNT|SUM)\s*\(", re.I)
_GLOBAL_EXTREMUM_SQL_RX = re.compile(r"\b(?:MAX|MIN)\s*\(", re.I)
_SUPERLATIVE_CLAIM_RX = re.compile(
    r"\b(?:largest|highest|biggest|maximum|most\s+expensive|highest[- ]value|top\s+overall)\b",
    re.I,
)
_GLOBAL_COUNT_CLAIM_RX = re.compile(
    r"\b(?:only\s+\d+|all\s+\d+|\d+\s+more|total\s+of\s+\d+|there\s+(?:are|were)\s+\d+)\b",
    re.I,
)
_SLICE_HEDGE_RX = re.compile(
    r"\b(?:at\s+least|sampled|sample\s+of|truncated|capped|partial\s+slice|first\s+\d+\s+rows?|"
    r"shown\s+slice|in\s+the\s+shown)\b",
    re.I,
)
_COMMON_WINDOW_INTS = frozenset({
    10, 12, 14, 15, 20, 24, 25, 30, 31, 45, 50, 60, 61, 90, 91, 120, 180, 365,
})
_SENTENCE_SPLIT_RX = re.compile(r"(?<=[.!?])\s+|\n+")


def _build_rounded_back(numbers: Iterable[Decimal]) -> tuple[set[Decimal], list[float]]:
    """Build O(N) exact + rounded lookup set and sorted float array for K/M shorthand."""
    exact: set[Decimal] = set()
    floats: list[float] = []
    q0, q1, q2 = Decimal("1"), Decimal("0.1"), Decimal("0.01")
    ten, hundred = Decimal("10"), Decimal("100")
    cap = Decimal("1e15")
    for raw in numbers:
        if not isinstance(raw, Decimal):
            continue
        aval = abs(raw)
        if aval >= cap:
            continue
        exact.add(raw)
        exact.add(aval)
        exact.add(aval.quantize(q0, rounding=ROUND_HALF_UP))
        exact.add(aval.quantize(q1, rounding=ROUND_HALF_UP))
        exact.add(aval.quantize(q2, rounding=ROUND_HALF_UP))
        if aval <= ten:
            pct = aval * hundred
            exact.add(pct.quantize(q0, rounding=ROUND_HALF_UP))
            exact.add(pct.quantize(q1, rounding=ROUND_HALF_UP))
            exact.add(pct.quantize(q2, rounding=ROUND_HALF_UP))
        try:
            floats.append(float(aval))
        except (OverflowError, ValueError):
            pass
    floats.sort()
    return exact, floats


def _matches_km_value(aval: Decimal, num_part: str, unit: str, sorted_floats: list[float]) -> bool:
    """True when ``aval`` with K/M ``unit`` matches a backing number within half-unit rounding."""
    if not sorted_floats:
        return False
    scale = 1_000.0 if unit == "k" else 1_000_000.0
    dp = len(num_part.split(".", 1)[1]) if "." in num_part else 0
    tol = (0.5 * (10.0 ** -dp)) * scale * 1.01
    target = float(aval) * scale
    lo = bisect_left(sorted_floats, target - tol)
    hi = bisect_right(sorted_floats, target + tol)
    return hi > lo


def _matches_km_shorthand(token: str, val: Decimal, plain: str, sorted_floats: list[float]) -> bool:
    """True when ``token`` appears with a K/M suffix (e.g. ``1.2M``, ``45.3K``) that matches
    a backing number within half-unit rounding tolerance."""
    if not sorted_floats:
        return False
    m = re.search(rf"(?<!\w){re.escape(token)}\s*([KkMm])\b", plain)
    if not m:
        return False
    return _matches_km_value(abs(val), token.lstrip("-"), m.group(1).lower(), sorted_floats)


def _is_metric_ranking_sql(sql_text: str, row_count: int) -> bool:
    """True when the SQL ends with a top-level ``ORDER BY <metric> [DESC|ASC] LIMIT N``
    ranking query (``row_count >= 1``) rather than an unordered or pure recency/ID slice."""
    if not sql_text or row_count < 1:
        return False
    matches = list(_ORDER_LIMIT_RX.finditer(sql_text))
    if not matches:
        return False
    order_clause = matches[-1].group("expr").strip()
    if not order_clause:
        return False
    # Inspect the primary sort term before the first top-level comma.
    depth = 0
    first_end = len(order_clause)
    for idx, ch in enumerate(order_clause):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            first_end = idx
            break
    primary = order_clause[:first_end].strip()
    primary = re.sub(r"\s+(?:ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?\s*$", "", primary, flags=re.I).strip()
    primary = re.sub(r"\s+NULLS\s+(?:FIRST|LAST)\s*$", "", primary, flags=re.I).strip()
    if not primary:
        return False
    # Pure recency/timestamp or opaque ID ordering is a slice, not a metric extremum.
    if _RECENCY_OR_ID_COL_RX.match(primary):
        return False
    return True


def _is_non_substantive_int_context(token: str, val: Decimal, plain: str) -> bool:
    """True when an integer token without commas/decimals appears ONLY in non-substantive
    contexts (times, aging buckets/windows, Top-N headings, 100%, or list/row ordinals)."""
    if "," in token or "." in token:
        return False
    ival = int(val)
    esc = re.escape(token)
    matches = list(re.finditer(rf"(?<!\d){esc}(?!\d)", plain))
    if not matches:
        return True
    if ival == 100 and all(plain[m.end():m.end() + 1] == "%" for m in matches):
        return True
    for m in matches:
        before = plain[max(0, m.start() - 24):m.start()]
        after = plain[m.end():m.end() + 24]
        # Time (e.g. 12:30, 10 AM/PM)
        if re.match(r"^\s*(?::\d{2}|\s*(?:AM|PM)\b)", after, re.I) or re.search(r":\s*$", before):
            continue
        # Ordinal / structural reference (row 12, #12, page 12, line 12, top 10)
        if re.search(r"(?:#|\b(?:row|line|page|step|option|tier|top|first|last|next|past)\s+)$", before, re.I):
            continue
        # Aging bucket / window range (31-60, 61-90, 90+, 30-day, 30 days)
        if ival in _COMMON_WINDOW_INTS and (
            re.match(r"^\s*(?:\+|[-–]\s*(?:day|days|month|months|week|weeks|\d+)|\s+(?:days?|months?|weeks?)\b)",
                     after, re.I)
            or re.search(r"(?:\b\d+\s*[-–]\s*|\b(?:last|past|over|within|under)\s+)$", before, re.I)
        ):
            continue
        return False
    return True


_DERIVED_ARITH_CAP = 80
_QUANT_BY_DP = (Decimal("1"), Decimal("0.1"), Decimal("0.01"))


def _build_derived_pool(numbers: Iterable[Decimal]) -> tuple[list[Decimal], list[float], set[Decimal]]:
    """Deterministically select up to ``_DERIVED_ARITH_CAP`` (80) distinct finite non-zero
    backing numbers sorted by float value for O(N log N) pairwise arithmetic verification."""
    cap = Decimal("1e15")
    distinct: set[Decimal] = set()
    for raw in numbers:
        if not isinstance(raw, Decimal) or not raw.is_finite() or raw == 0:
            continue
        if abs(raw) >= cap:
            continue
        distinct.add(raw)
    if len(distinct) > _DERIVED_ARITH_CAP:
        by_mag = sorted(distinct, key=lambda d: (abs(d), d))
        half = _DERIVED_ARITH_CAP // 2
        chosen = list(dict.fromkeys([*by_mag[:half], *by_mag[-half:]]))[:_DERIVED_ARITH_CAP]
    else:
        chosen = list(distinct)
    paired: list[tuple[float, Decimal]] = []
    for d in chosen:
        try:
            paired.append((float(d), d))
        except (OverflowError, ValueError):
            continue
    paired.sort(key=lambda item: (item[0], item[1]))
    return [d for _, d in paired], [f for f, _ in paired], set(chosen)


def _rounded_eq(expr_val: Decimal, target: Decimal, dp: int) -> bool:
    """True when ``expr_val`` equals ``target`` either exactly or rounded to ``dp`` (0..2)
    decimal places under half-up or half-even rounding."""
    if expr_val == target:
        return True
    if dp > 2:
        return False
    q = _QUANT_BY_DP[dp]
    try:
        return (
            expr_val.quantize(q, rounding=ROUND_HALF_UP) == target
            or expr_val.quantize(q, rounding=ROUND_HALF_EVEN) == target
        )
    except InvalidOperation:
        return False


def _matches_derived_arithmetic(
    val: Decimal,
    num_part: str,
    pool_decs: Sequence[Decimal],
    pool_floats: Sequence[float],
    pool_set: set[Decimal],
    *,
    is_pct: bool = False,
) -> bool:
    """True when ``val`` equals ``a - b``, ``a + b``, ``round(a / b, 0..2)`` (distinct
    indices), or (when ``is_pct`` is True) ``round(100 * a / b, 0..2)`` (distinct indices)
    for any pair ``(a, b)`` in the bounded backing pool (< 2ms)."""
    if not pool_decs:
        return False
    dp = len(num_part.split(".", 1)[1]) if "." in num_part else 0
    # Fast exact O(N) check for a + b and a - b
    for b in pool_decs:
        if (val - b) in pool_set or (val + b) in pool_set:
            return True
    if dp > 2:
        return False
    try:
        ftarget = float(val)
    except (OverflowError, ValueError):
        return False
    tol = (0.5 * (10.0 ** -dp)) * 1.01 + 1e-9
    hundred = Decimal(100)

    def _window(center: float, radius: float) -> range:
        lo = bisect_left(pool_floats, center - radius)
        hi = bisect_right(pool_floats, center + radius)
        return range(lo, hi)

    for b_idx, (b, fb) in enumerate(zip(pool_decs, pool_floats)):
        afb = abs(fb)
        if dp >= 1:
            # a + b ≈ val  =>  a ≈ val - b (decimal rounding only; integer a±b must be exact above)
            for idx in _window(ftarget - fb, tol):
                if _rounded_eq(pool_decs[idx] + b, val, dp):
                    return True
            # a - b ≈ val  =>  a ≈ val + b
            for idx in _window(ftarget + fb, tol):
                if _rounded_eq(pool_decs[idx] - b, val, dp):
                    return True
        # a / b ≈ val  =>  a ≈ val * b (distinct indices: never match x/x == 1)
        for idx in _window(ftarget * fb, tol * afb + 1e-9):
            if idx == b_idx:
                continue
            try:
                if _rounded_eq(pool_decs[idx] / b, val, dp):
                    return True
            except InvalidOperation:
                pass
        # 100 * a / b ≈ val  =>  a ≈ (val / 100) * b (percentage context only; distinct indices)
        if is_pct:
            for idx in _window((ftarget * 0.01) * fb, (tol * 0.01) * afb + 1e-9):
                if idx == b_idx:
                    continue
                try:
                    if _rounded_eq((hundred * pool_decs[idx]) / b, val, dp):
                        return True
                except InvalidOperation:
                    pass
    return False


def _in_user_texts(token: str, user_text: str) -> bool:
    """True when ``token`` literally appears as a whole numeric token in the user's prompt
    or attached file text (never matching interior comma/decimal/sign substrings)."""
    if not user_text or not token:
        return False
    prefix = r"(?<!\d)(?<!\d[.,])" + ("" if token.startswith("-") else r"(?<!-)")
    suffix = r"(?!\d)(?![.,]\d)"
    return bool(re.search(rf"{prefix}{re.escape(token)}{suffix}", user_text))


def numeric_grounding_issues(
    answer_text: str,
    trail: Sequence[Mapping[str, Any]],
    *,
    asked: Sequence[str] = (),
    files: Sequence[str] = (),
    question: str = "",
    attached_text: str = "",
) -> list[str]:
    """Pure deterministic (<5ms) pre-release numeric grounding detector.

    Flags ONLY high-precision, near-zero-false-positive red flags:
    1. Unresolved inline references (``rendered.bad``, which would render as ``[?]`` /
       ``(not available)``).
    2. Substantive multi-digit/currency/count figures in ``answer_text`` not present in any
       tool result read, user prompt, or attached document (nor explained by exact rounding,
       K/M shorthand, simple pairwise arithmetic ``a±b``, ``a/b``, ``100*a/b``, years, dates,
       record IDs, or non-substantive windows/ordinals).
    3. Global superlative or totality/count assertions made when a ``plx.sql`` call in
       ``trail`` hit a SQL ``LIMIT`` / truncation without a covering uncapped
       ``COUNT(*)`` / ``MAX(...)`` / ``ORDER BY ... DESC LIMIT 1`` query.
    """
    from . import ask_refs

    raw = str(answer_text or "").strip()
    if not raw or not ask_refs.returned(trail):
        return []

    plain = _FENCE_STRIP_RX.sub(" ", raw)
    issues: list[str] = []

    all_asked = [*asked, *([question] if question else ())]
    all_files = [*files, *([attached_text] if attached_text else ())]
    user_text = "\n".join(str(s) for s in (*all_asked, *all_files) if s)

    # 1. Unresolved inline references (rendered.bad -> [?] / (not available))
    back = ask_refs.backing(trail, all_asked, all_files)
    rendered = ask_refs.render(raw, trail, all_asked, files=all_files, back=back)
    if rendered.bad:
        shown_bad = [str(b) for b in rendered.bad[:4]]  # guard-ok: prompt summary caps listed refs; full count noted when >4
        count_prefix = f"{len(rendered.bad)} total, including: " if len(rendered.bad) > 4 else ""
        issues.append(
            "unresolved inline reference(s) (would render as [?] / (not available)): "
            + count_prefix + "; ".join(shown_bad)
        )

    # 2. High-precision untraced substantive figures
    if rendered.untraced:
        rounded_back, sorted_floats = _build_rounded_back(back.numbers)
        derived_pool: Optional[tuple[list[Decimal], list[float], set[Decimal]]] = None
        bad_nums: list[str] = []
        for tok in rendered.untraced:
            t = str(tok or "").strip()
            if not _PURE_NUM_RX.match(t):
                continue
            if _in_user_texts(t, user_text):
                continue
            suffix = t[-1].lower() if t and t[-1] in "KkMm" else ""
            num_part = t[:-1] if suffix else t
            try:
                val = Decimal(num_part.replace(",", ""))
            except InvalidOperation:
                continue
            aval = abs(val)
            # Ignore single-digit integers without shorthand suffix (ordinals/small options)
            if not suffix and "." not in num_part and "," not in num_part and aval < Decimal(10):
                continue
            # Ignore 4-digit positive calendar years
            if (
                not suffix
                and not num_part.startswith("-")
                and "." not in num_part
                and "," not in num_part
                and Decimal(1990) <= val <= Decimal(2099)
            ):
                continue
            if suffix:
                if _matches_km_value(aval, num_part.lstrip("-"), suffix, sorted_floats):
                    continue
            else:
                if val in rounded_back or aval in rounded_back:
                    continue
                if _matches_km_shorthand(num_part, aval, plain, sorted_floats):
                    continue
                if not num_part.startswith("-") and _is_non_substantive_int_context(num_part, aval, plain):
                    continue
                if derived_pool is None:
                    derived_pool = _build_derived_pool(back.numbers)
                is_pct = bool(re.search(  # guard-ok: syntactic percentage unit suffix check (%, percent, pct, pp, percentage), not domain meaning
                    rf"(?<!\d){re.escape(num_part)}\s*(?:%|percent\b|pct\b|pp\b|percentage\b)",
                    plain,
                    re.I,
                ))
                if _matches_derived_arithmetic(val, num_part, *derived_pool, is_pct=is_pct):
                    continue
            if t not in bad_nums:
                bad_nums.append(t)
        if bad_nums:
            issues.append(
                f"untraced figure(s) not in any tool result: {', '.join(bad_nums[:8])}"
            )

    # 2. LIMIT-hit global count / superlative claim without an uncapped aggregate or top-1
    has_truncated_slice = False
    has_global_count = False
    has_global_extremum = False
    for ev in trail:
        if ev.get("type") != "tool_call" or ev.get("name") != TOOL or ev.get("is_error"):
            continue
        got = _parsed(ev.get("result"))
        if not isinstance(got, Mapping) or "error" in got:
            continue
        args = ev.get("arguments") or ev.get("input") or {}
        sql_text = str(args.get("sql") or "") if isinstance(args, Mapping) else ""
        is_measure = isinstance(args, Mapping) and isinstance(args.get("measure"), str)
        prof = got.get("profile") if isinstance(got.get("profile"), Mapping) else {}
        truncated = bool(got.get("truncated"))
        limit_hit = bool(prof.get("limit_hit"))
        rc = got.get("row_count")
        row_count = int(rc) if isinstance(rc, int) and not isinstance(rc, bool) else len(got.get("rows") or ())
        is_top1 = bool(sql_text and row_count <= 1 and _TOP1_SQL_RX.search(sql_text))
        is_metric_rank = _is_metric_ranking_sql(sql_text, row_count)
        if truncated or (limit_hit and not is_top1):
            has_truncated_slice = True
        if not truncated and not limit_hit:
            if is_measure or (sql_text and _GLOBAL_COUNT_SQL_RX.search(sql_text)):
                has_global_count = True
            if (is_measure and isinstance(args, Mapping) and args.get("by")) or (
                sql_text and _GLOBAL_EXTREMUM_SQL_RX.search(sql_text)
            ):
                has_global_extremum = True
        if (is_top1 or is_metric_rank) and not truncated:
            has_global_extremum = True

    if has_truncated_slice and not (has_global_count and has_global_extremum):
        claims: list[str] = []
        for sent in _SENTENCE_SPLIT_RX.split(plain):
            s = sent.strip()
            if not s or _SLICE_HEDGE_RX.search(s):
                continue
            if not has_global_extremum:
                for m in _SUPERLATIVE_CLAIM_RX.finditer(s):
                    hit = m.group(0).strip()
                    if hit not in claims:
                        claims.append(hit)
            if not has_global_count:
                for m in _GLOBAL_COUNT_CLAIM_RX.finditer(s):
                    hit = m.group(0).strip()
                    if hit not in claims:
                        claims.append(hit)
        if claims:
            issues.append(
                "LIMIT-truncated SQL slice used for global claim "
                f"({', '.join(claims[:4])}) without an uncapped COUNT(*)/MAX(...)/ORDER BY ... DESC LIMIT 1"
            )

    return issues


def numeric_grounding_prompt(issues: Sequence[str]) -> str:
    """Surgical user-role corrective turn prompt naming ONLY the detected grounding issues."""
    details = "; ".join(str(i) for i in issues[:8] if i)
    return (
        "Before finalizing: verify these figure(s) directly in plx.sql "
        "(do not mentally sum, hand-count raw rows, sum COUNT(DISTINCT) across subgroups, "
        "leave unresolved {{...}} references, or infer global counts/maxima from LIMIT-truncated slices): "
        f"{details}. "
        "Write the complete standalone final answer directly for the user. "
        "NEVER mention checking, re-checking, verifying, prior answers, or which figures were flagged."
    )


def _answer_figures(text: str, back: Any, near: set[Decimal]) -> list[tuple[str, Decimal]]:
    """The figures written in the answer ``text`` that the rows read hold (as read, or
    rounded to the places printed): ``(as written, magnitude)``, each place once."""
    from . import ask_refs
    numbers = getattr(back, "numbers", None) or set()
    plain = ask_refs.signs(ask_refs._SKIP_BLOCKS.sub(" ", str(text or "")))
    out: list[tuple[str, Decimal]] = []
    for m in ask_refs._NUMBER.finditer(plain):
        try:
            d = abs(Decimal(m.group(0).replace(",", "")))
        except InvalidOperation:
            continue
        if d and (d in numbers or d in near):
            out.append((m.group(0).lstrip("-"), d))
    return out


def _worked_from(val: Decimal, dp: int, pct: bool, shown: Sequence[tuple[str, Decimal]]
                 ) -> Optional[str]:
    """How ``val`` (a magnitude printed to ``dp`` places) is worked out from two other
    figures of the answer the rows read hold (``shown``, as printed): exactly ``a + b`` or
    ``a - b``, or, for a percentage (``pct``), ``a / b`` as a share rounded to ``dp``
    places; None when no two of them give it. Only the
    answer's own held figures are operands (never every number read: over a whole result
    almost any small figure is some sum or ratio of two)."""
    if dp > 2:
        return None
    for i, (sa, a) in enumerate(shown):
        for j, (sb, b) in enumerate(shown):
            if i == j:
                continue
            # as printed, a sum or difference is exact (19 + 71.9 is 90.9, never 91)
            if i < j and a + b == val:
                return f"{sa} + {sb}"
            if a > b and a - b == val:
                return f"{sa} \u2212 {sb}"
            if pct and b and _rounded_eq(Decimal(100) * a / b, val, dp):
                return f"{sa} of {sb}"
    return None


def sort_figures(untraced: Sequence[str], back: Any, text: str = ""
                 ) -> tuple[list[str], list[str], list[str]]:
    """``untraced`` (figures typed in an answer that no result holds as written) sorted by
    what the rows read (``back``: ``ask_refs.Backing``) say of each: ``(held, worked_out,
    missing)``.

    * held: a value read, rounded to the places the answer prints (776.91699 as 776.9,
      -640.613 as -640.6; ``_build_rounded_back``, the grounding check's own test), a sum
      of one result column (``Backing`` holds those), or a code the rows read hold;
    * worked_out: the sum or difference of two other figures of the answer ``text`` that
      the rows read hold, or for a percentage their share (``_worked_from``), said with how
      ("91 = 150 \u2212 59");
    * missing: anything else (a code or date no read holds included)."""
    held: list[str] = []
    worked: list[str] = []
    missing: list[str] = []
    numbers = getattr(back, "numbers", None)
    if not numbers and not getattr(back, "codes", None):
        return held, worked, [str(u) for u in untraced]
    near, _floats = _build_rounded_back(numbers or ())
    shown: Optional[list[tuple[str, Decimal]]] = None
    from . import ask_refs
    plain = ask_refs.signs(str(text or ""))
    for tok in untraced:
        t = str(tok or "").strip()
        val: Optional[Decimal] = None
        if _PURE_NUM_RX.match(t) and t[-1] not in "KkMm":
            try:
                val = Decimal(t.replace(",", ""))
            except InvalidOperation:
                val = None
        if val is None:
            # a code: held when the rows read hold it (``Backing.codes``, the way a system
            # writes it with spaces round its hyphen too); a kept turn's list predates that
            codes = getattr(back, "codes", None) or set()
            (held if t.lower() in codes else missing).append(t)
            continue
        if val in near or abs(val) in near:
            held.append(t)
            continue
        if shown is None:
            shown = _answer_figures(text, back, near)
        num = t.lstrip("-")
        dp = len(num.split(".", 1)[1]) if "." in num else 0
        pct = bool(re.search(rf"(?<![0-9.,]){re.escape(num)}\s*%", plain))
        how = _worked_from(abs(val), dp, pct, shown)
        if how:
            worked.append(f"{t} = {how}")
        else:
            missing.append(t)
    return held, worked, missing


def with_trace(got: Inspection, traced: int, untraced: Sequence[str], back: Any = None,
               text: str = "") -> Inspection:
    """``got`` with the figure trace of the shown answer: ``traced`` figures tied to the
    rows read (the host's own working), and ``untraced`` ones no read holds as written,
    sorted by ``sort_figures`` against the rows read (``back``; without it every one is
    said as not found) and the answer's own ``text``. Each figure is named once, in the payload's ``worked_out`` or
    ``not_found`` list; the line says how many of each. An answer with no measure is still
    checked this far (status ``partial``); none of either: as it was."""
    held, worked, missing = sort_figures(untraced, back, text) if untraced else ([], [], [])
    checks = list(got.checks)
    matched = traced + len(held)
    if matched:
        checks.append(Check("trace", True, f"{_count(matched, 'figure')} "
                            f"{'matches' if matched == 1 else 'match'} the rows read", ""))
    if worked:
        checks.append(Check("trace", None, f"{_count(len(worked), 'figure')} worked out from "
                            "other figures of the answer", ""))
    if missing:
        checks.append(Check("trace", False,
                            f"{_count(len(missing), 'figure')} not found in any read", ""))
    if checks == got.checks:
        return got
    status = got.status
    if status == "not_checked":
        status = "partial"
    elif status == "agrees" and (missing or worked):
        status = "partial"
    return Inspection(status, checks, got.seconds, None if status != "not_checked" else got.why,
                      worked_out=worked, not_found=missing)


# The figure trace as a turn kept before ``sort_figures`` said it (this module's own words,
# ``with_trace`` up to 2026-12-05): its line named every untraced figure, its detail again.
_KEPT_TRACED = re.compile(r"^([0-9][0-9,]*) figures? tied to the rows read$")
_KEPT_UNTRACED = re.compile(r"^[0-9][0-9,]* figures? not tied to any read \(.*\)$")
_KEPT_DETAIL = re.compile(r"^(?:not in any result read: |[0-9][0-9,]* printed figures? "
                          r"recomputed from the rows read)")


def kept(payload: Any, untraced: Sequence[str], back: Any, text: str = "") -> Any:
    """A kept turn's inspection (``payload``) said as ``with_trace`` says it now: a payload
    from before the figures were sorted (no ``not_found``) has its trace taken out of its
    line and detail and made again from the turn's ``untraced`` figures sorted against
    ``back`` (the rows the turn kept, ``ask_refs.backing``: fewer than the session read, so
    a figure found there was read, and one not found there is said as before). Its other
    checks and its status stay; a payload already sorted is as it was; one whose line this
    module did not write keeps its line, with every untraced figure as not found."""
    if not isinstance(payload, Mapping) or "not_found" in payload:
        return payload
    plain = str(payload.get("plain") or "")
    head = next((h for h in ("Checked: ", "Check found a problem: ") if plain.startswith(h)), None)
    status = str(payload.get("status") or "")
    if head is None or status not in ("agrees", "disagrees", "partial"):
        # not a line this module wrote: every untraced figure stays said as not found
        return {**payload, "worked_out": [], "not_found": [str(u) for u in untraced]}
    traced, others = 0, []
    for part in plain[len(head):].rstrip(".").split("; "):
        m = _KEPT_TRACED.match(part)
        if m:
            traced = int(m.group(1).replace(",", ""))
        elif part and not _KEPT_UNTRACED.match(part):
            others.append(part)
    detail = [d for d in payload.get("detail") or () if not _KEPT_DETAIL.match(str(d))]
    got = Inspection(status, [Check("kept", None, p, "") for p in others],
                     float(payload.get("seconds") or 0))
    out = with_trace(got, traced, list(untraced), back, text)
    return {**out.payload(), "status": status, "detail": detail}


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
