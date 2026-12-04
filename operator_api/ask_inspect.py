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
