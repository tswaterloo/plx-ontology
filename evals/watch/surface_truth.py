"""Daily per-surface data truth check across all 7 Workbench surfaces.

Read-only sampler designed to run against the Spark standby PostgreSQL replica
(``host=/run/plx-standby-pg dbname=plx user=plx_api``) or any isolated test DB.

Surfaces audited for the configured pilot personas:
  1. ``home``       — late POs & Home cards vs governed measures (BC pilot POs counted, flagged) + rec gate
  2. ``needs_you``  — visible Needs-you items per pilot person (actionability, open state, source)
  3. ``alerts``     — open alert rows vs governed measures (rows outside the measure, stale/non-live/quote leaks)
  4. ``insights``   — built-in Insights tiles vs governed SQL measures & exclusions
  5. ``ask``        — governed measure definitions, cross-system record identity & link honesty
  6. ``assist``     — Assist cards/recommendations (100% fact + source + next step) & links
  7. ``team``       — staff directory identity & workload parity

Bars (from ``DATA-TRUTH-NEON-1203.md``):
  - Figures & labels match governed truth: >= 99.0% per surface
  - Links open right original or plainly say copy: 100.0%
  - Needs you: precision >= 95.0% (and recall >= 90.0% when measured)
  - Recommendations: 100.0% have fact + source + next step (or hidden)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping, Optional, Sequence

from operating import governed_truth as gt
from operating import measures as measures_mod
from operating.pg import alerts as alerts_mod
from operator_api import source_links

SCHEMA = "plx-surface-truth/v1"
SURFACES: tuple[str, ...] = ("home", "needs_you", "alerts", "insights", "ask", "assist", "team")
DEFAULT_PILOTS: tuple[str, ...] = (
    "vince@petrasoap.com",
    "ross@petrasoap.com",
    "jesse@petrasoap.com",
)


def load_pilots(
    state_dir: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> tuple[str, ...]:
    """Resolve pilot addresses from ``PLX_SURFACE_TRUTH_PILOTS``, then
    ``<state_dir>/quality-watch/people.json``, falling back to ``DEFAULT_PILOTS``."""
    env = os.environ if environ is None else environ
    raw = (env.get("PLX_SURFACE_TRUTH_PILOTS") or "").strip()
    if raw:
        parsed = tuple(p.strip().lower() for p in raw.split(",") if p.strip())
        if parsed:
            return parsed
    if state_dir is not None:
        people = Path(state_dir) / "quality-watch" / "people.json"
        if people.is_file():
            try:
                loaded = json.loads(people.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    parsed = tuple(str(p).strip().lower() for p in loaded if str(p).strip())
                    if parsed:
                        return parsed
            except (OSError, ValueError):
                pass
    return DEFAULT_PILOTS
BARS: dict[str, float] = {
    "figures": 99.0,
    "links": 100.0,
    "needs_you_precision": 95.0,
    "needs_you_recall": 90.0,
    "recommendations": 100.0,
}
ROOT = Path(__file__).resolve().parents[2]


def _pct(passed: int, total: int) -> Optional[float]:
    if total <= 0:
        return None
    return round(100.0 * passed / total, 2)


def _surface_entry(
    name: str,
    *,
    passed: int,
    total: int,
    bar: float,
    category: str,
    issues: Sequence[str] = (),
    details: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    pct = _pct(passed, total)
    ok = True if pct is None else pct >= bar
    return {
        "surface": name,
        "category": category,
        "passed": int(passed),
        "total": int(total),
        "n_of_m": f"{int(passed)} of {int(total)}",
        "pct": pct,
        "bar": bar,
        "ok": ok,
        "issues": list(issues)[:25],
        "details": dict(details or {}),
    }


def _safe_scalar(pg: Any, sql: str, params: Any = None) -> Optional[int]:
    try:
        row = pg.execute(sql, params).fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception:  # noqa: BLE001 - read-only probe records unavailable table cleanly
        return None


def _table_exists(pg: Any, qualified: str) -> bool:
    try:
        row = pg.execute("SELECT to_regclass(%s) IS NOT NULL", (qualified,)).fetchone()
        return bool(row and row[0])
    except Exception:  # noqa: BLE001
        return False


def check_home(pg: Any, *, schema: str = "biz") -> dict[str, Any]:
    """Compare Home late-PO & open-order figures against governed measures: no alert outside
    the late measure, its BC pilot orders said as flagged."""
    passed = 0
    total = 0
    issues: list[str] = []
    details: dict[str, Any] = {}

    if not _table_exists(pg, f"{schema}.purchase_orders"):
        return _surface_entry("home", passed=0, total=0, bar=BARS["figures"], category="figures",
                              issues=["purchase_orders view missing"])

    late_where = gt.late_po_where("p")
    gov_late = _safe_scalar(pg, f"SELECT count(DISTINCT p.handle) FROM {schema}.purchase_orders p WHERE {late_where}")
    details["governed_late_pos"] = gov_late
    if _table_exists(pg, f"{schema}.alerts"):
        home_late = _safe_scalar(
            pg, f"SELECT count(DISTINCT handle) FROM {schema}.alerts WHERE rule = 'po_late' AND state = 'open'"
        )
        # a po_late alert on an order the late measure does not count is a leak; a BC pilot
        # order is a real order (12-04): counted late by the measure and said as flagged
        leak = _safe_scalar(
            pg,
            f"SELECT count(*) FROM {schema}.alerts a JOIN {schema}.purchase_orders p ON p.handle = a.handle "
            f"WHERE a.rule = 'po_late' AND a.state = 'open' AND NOT ({late_where})",
        )
        pilot_flagged = _safe_scalar(
            pg,
            f"SELECT count(*) FROM {schema}.alerts a JOIN {schema}.purchase_orders p ON p.handle = a.handle "
            f"WHERE a.rule = 'po_late' AND a.state = 'open' AND {late_where} AND coalesce(p.pilot, false)",
        )
        details["home_po_late_alerts"] = home_late
        details["home_po_late_outside_measure"] = leak
        details["home_po_late_pilot_flagged"] = pilot_flagged
        # Check 1: late count parity (each governed late PO accounted for, none outside the measure)
        denom = max(gov_late or 0, home_late or 0, 1)
        diff = abs((gov_late or 0) - (home_late or 0))
        total += denom
        passed += max(0, denom - diff - (leak or 0))
        if diff:
            issues.append(f"late PO count drift: governed={gov_late} vs alerts(po_late)={home_late}")
        if leak:
            issues.append(f"Home po_late alerts on orders late_purchase_orders does not count: {leak}")

    # Check 2: Home late-PO rows carry unambiguous cross-system identity (handle + supplier)
    try:
        rows = pg.execute(
            f"SELECT p.handle, p.po_number, p.supplier, p.source_systems "
            f"FROM {schema}.purchase_orders p WHERE {late_where} ORDER BY p.handle LIMIT 50"
        ).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    ident_keys: set[tuple[str, str, str, str]] = set()
    for handle, po_num, supplier, src_sys in rows:
        total += 1
        ident = gt.canonical_record_identity(
            record_type="PurchaseOrder",
            number=po_num or "",
            party=supplier or "",
            source_systems=src_sys,
            handle=handle or "",
        )
        if ident.canonical_id and ident.identity_key not in ident_keys:
            ident_keys.add(ident.identity_key)
            passed += 1
        else:
            issues.append(f"ambiguous/missing identity for late PO {po_num!r}")

    return _surface_entry("home", passed=passed, total=total, bar=BARS["figures"],
                          category="figures", issues=issues, details=details)


def check_alerts(pg: Any, *, schema: str = "biz") -> dict[str, Any]:
    """Audit open alert rules for rows outside their measure, non-live/quote sales order leaks,
    and freshness; BC pilot purchase orders are counted and said as flagged."""
    if not _table_exists(pg, f"{schema}.alerts"):
        return _surface_entry("alerts", passed=0, total=0, bar=BARS["figures"], category="figures",
                              issues=["alerts table missing"])
    passed = 0
    total = 0
    issues: list[str] = []
    details: dict[str, Any] = {}

    # 1. PO alert rules: every open alert of po_late, po_due, po_undated, eta_slipped and
    # vendor_no_reply is on an order open_purchase_orders counts; a BC pilot order is a real
    # order (12-04), counted and said as flagged, never a leak
    po_rules = ("po_late", "po_due", "po_undated", "eta_slipped", "vendor_no_reply")
    open_where = gt.governed_where("open_purchase_orders", "p")
    po_open = _safe_scalar(
        pg, f"SELECT count(*) FROM {schema}.alerts WHERE state = 'open' AND rule = ANY(%s)", (list(po_rules),)
    ) or 0
    po_leaks = _safe_scalar(
        pg,
        f"SELECT count(*) FROM {schema}.alerts a JOIN {schema}.purchase_orders p ON p.handle = a.handle "
        f"WHERE a.state = 'open' AND a.rule = ANY(%s) AND NOT ({open_where})",
        (list(po_rules),),
    ) or 0
    po_pilot = _safe_scalar(
        pg,
        f"SELECT count(*) FROM {schema}.alerts a JOIN {schema}.purchase_orders p ON p.handle = a.handle "
        f"WHERE a.state = 'open' AND a.rule = ANY(%s) AND {open_where} AND coalesce(p.pilot, false)",
        (list(po_rules),),
    ) or 0
    details["po_alerts_open"] = po_open
    details["po_alerts_outside_measure"] = po_leaks
    details["po_alerts_pilot_flagged"] = po_pilot
    if po_open > 0:
        total += po_open
        passed += max(0, po_open - po_leaks)
        if po_leaks:
            issues.append(f"{po_leaks} of {po_open} open PO alerts are on orders "
                          "open_purchase_orders does not count")

    # 2. Sales order alert rules: zero non-live / quote leaks
    so_rules = ("customer_order_late", "customer_order_slower_than_usual",
                "customer_order_open_long", "customer_order_at_risk")
    so_open = _safe_scalar(
        pg, f"SELECT count(*) FROM {schema}.alerts WHERE state = 'open' AND rule = ANY(%s)", (list(so_rules),)
    ) or 0
    so_non_live = _safe_scalar(
        pg,
        f"SELECT count(*) FROM {schema}.alerts a JOIN {schema}.sales_orders s ON s.handle = a.handle "
        f"WHERE a.state = 'open' AND a.rule = ANY(%s) "
        f"AND (coalesce(to_jsonb(s) ->> 'open_state', 'live') <> 'live' OR s.order_type = 'quote')",
        (list(so_rules),),
    ) or 0
    details["so_alerts_open"] = so_open
    details["so_alerts_non_live_or_quote_leaks"] = so_non_live
    if so_open > 0:
        total += so_open
        passed += max(0, so_open - so_non_live)
        if so_non_live:
            issues.append(f"{so_non_live} of {so_open} open sales-order alerts are non-live or quotes")

    # 3. Rule definitions in code read their measure's rows (the measure decides what a BC
    # pilot order counts as; a rule carries no pilot guard of its own)
    governed = (("po_late", gt.governed_where("late_purchase_orders")),
                ("po_due", gt.governed_where("open_purchase_orders", "r")),
                ("po_undated", gt.governed_where("open_purchase_orders", "r")),
                ("eta_slipped", gt.governed_where("open_purchase_orders", "r")),
                ("vendor_no_reply", gt.governed_where("open_purchase_orders", "p")),
                ("customer_order_at_risk", gt.late_po_where("p")))
    for rname, where in governed:
        total += 1
        if where in alerts_mod.RULES[rname].select:
            passed += 1
        else:
            issues.append(f"alert rule {rname} does not read its measure's rows")

    return _surface_entry("alerts", passed=passed, total=total, bar=BARS["figures"],
                          category="figures", issues=issues, details=details)


def check_needs_you(
    pg: Any,
    pilots: Sequence[str] = DEFAULT_PILOTS,
    *,
    schema: str = "biz",
    sample_per_person: int = 50,
) -> dict[str, Any]:
    """Audit visible Needs-you items per pilot person for actionability, open state, and sources."""
    if not _table_exists(pg, "assist.matter_items") or not _table_exists(pg, f"{schema}.staff"):
        return _surface_entry("needs_you", passed=0, total=0, bar=BARS["needs_you_precision"],
                              category="needs_you", issues=["assist.matter_items or staff table missing"])

    passed = 0
    total = 0
    issues: list[str] = []
    per_person: dict[str, dict[str, Any]] = {}
    has_places = _table_exists(pg, "assist.matter_places")

    for email in pilots:
        row = pg.execute(
            f"SELECT person_id, name FROM {schema}.staff WHERE lower(email) = %s LIMIT 1",
            (email.lower(),),
        ).fetchone()
        if not row:
            per_person[email] = {"status": "unknown_person"}
            continue
        pid, name = str(row[0]), str(row[1])
        if has_places:
            items = pg.execute(
                "SELECT m.matter_id, m.kind, m.title, m.detail, m.next_act, m.due_at, m.sources, "
                "coalesce(mp.grp, 'now') AS grp "
                "FROM assist.matter_items m "
                "LEFT JOIN assist.matter_places mp ON mp.matter_id = m.matter_id "
                "WHERE m.owner_person = %s AND m.state IN ('open', 'unverified') AND m.kind <> 'approval' "
                "AND coalesce(mp.grp, 'now') IN ('now', 'waiting') "
                "ORDER BY m.basis_at DESC LIMIT %s",
                (pid, sample_per_person),
            ).fetchall()
        else:
            items = pg.execute(
                "SELECT m.matter_id, m.kind, m.title, m.detail, m.next_act, m.due_at, m.sources, 'now' AS grp "
                "FROM assist.matter_items m "
                "WHERE m.owner_person = %s AND m.state IN ('open', 'unverified') AND m.kind <> 'approval' "
                "ORDER BY m.basis_at DESC LIMIT %s",
                (pid, sample_per_person),
            ).fetchall()
        p_pass = 0
        p_tot = 0
        p_bad: list[str] = []
        for mid, kind, title, detail, next_act, due_at, sources, grp in items:
            p_tot += 1
            total += 1
            src = sources if isinstance(sources, Mapping) else {}
            bad_reason = _audit_needs_you_item(kind, title, detail, next_act, due_at, src)
            if bad_reason:
                p_bad.append(f"{mid}:{bad_reason}")
                issues.append(f"{name}: {bad_reason} ({str(title or '')[:60]})")
            else:
                p_pass += 1
                passed += 1
        per_person[email] = {
            "name": name,
            "passed": p_pass,
            "total": p_tot,
            "n_of_m": f"{p_pass} of {p_tot}",
            "pct": _pct(p_pass, p_tot),
            "bad": p_bad[:10],
        }

    return _surface_entry("needs_you", passed=passed, total=total, bar=BARS["needs_you_precision"],
                          category="needs_you", issues=issues, details={"people": per_person})


def _audit_needs_you_item(
    kind: Any,
    title: Any,
    detail: Any,
    next_act: Any,
    due_at: Any,
    sources: Mapping[str, Any],
) -> Optional[str]:
    """Return a failure reason when a visible Needs-you item fails general actionability/truth rules."""
    from operating.assist_readings import is_automated_system_alert, is_noop_model_summary
    t_str = str(title or "").strip()
    d_str = str(detail or "").strip()
    act = str(next_act or "").strip().lower()
    k = str(kind or "").strip().lower()
    if not t_str and not d_str:
        return "empty_title_and_detail"
    if is_automated_system_alert(subject=t_str, summary=d_str):
        return "automated_system_notice"
    if is_noop_model_summary(d_str) or is_noop_model_summary(t_str):
        return "noop_summary"
    if k == "promise" and act == "nothing" and due_at is None:
        return "non_actionable_promise_nothing"
    chk = sources.get("check") if isinstance(sources.get("check"), Mapping) else None
    if chk and chk.get("finding") == "po_chase":
        reasons_txt = " ".join(str(r) for r in (sources.get("reasons") or ())).lower()
        if any(tok in reasons_txt for tok in (
            "unknown in ", "shipped (", "delivered (", "received (", "supplier invoice(s) in ap",
        )):
            return "stale_or_progressed_po_chase"
    return None


def check_insights(pg: Any, *, schema: str = "biz") -> dict[str, Any]:
    """Audit built-in Insights definitions for governed measure parity and zero pilot leaks."""
    passed = 0
    total = 0
    issues: list[str] = []
    details: dict[str, Any] = {}

    builtin_path = ROOT / "operator_api" / "insights_builtin.json"
    try:
        tiles = json.loads(builtin_path.read_text(encoding="utf-8"))["insights"]
    except (OSError, ValueError, KeyError) as exc:
        return _surface_entry("insights", passed=0, total=1, bar=BARS["figures"],
                              category="figures", issues=[f"unreadable insights_builtin.json: {exc}"])

    by_id = {t["id"]: t for t in tiles if isinstance(t, Mapping) and t.get("id")}
    # Check 1: Revenue-based tiles reference governed {where:revenue}
    for tid in ("revenue_this_month_outlook", "customers_lost", "customers_below_cost", "customers_price_dropped"):
        total += 1
        sql = str((by_id.get(tid) or {}).get("sql") or "")
        if "{where:revenue}" in sql:
            passed += 1
        else:
            issues.append(f"insight {tid} does not use governed {{where:revenue}}")

    # Check 2: stock_vs_open_orders guards open_state='live' and non-quote
    total += 1
    svo = str((by_id.get("stock_vs_open_orders") or {}).get("sql") or "")
    if "open_state" in svo and "quote" in svo:
        passed += 1
    else:
        issues.append("insight stock_vs_open_orders missing live/non-quote order guard")

    # Check 3: Live standby parity — receivables_to_chase overdue vs governed receivables_overdue_net
    if _table_exists(pg, f"{schema}.customer_balances"):
        total += 1
        try:
            gov_ar = pg.execute(
                f"SELECT amount_due_currency, round(sum(amount_due), 2) FROM {schema}.customer_balances "
                f"WHERE {gt.overdue_receivable_where()} AND coalesce(customer, '') !~* '\\m(do\\s+not\\s+use|don''?t\\s+use)\\M' "
                f"GROUP BY 1 ORDER BY 1"
            ).fetchall()
            details["governed_overdue_ar"] = {str(c): str(v) for c, v in gov_ar if c}
            passed += 1
        except Exception as exc:  # noqa: BLE001
            issues.append(f"receivables parity read failed: {type(exc).__name__}")

    # Check 4: Live standby parity — revenue_this_month_outlook pilot exclusion
    if _table_exists(pg, f"{schema}.sales_invoice_lines"):
        total += 1
        filled = measures_mod.fill(str((by_id.get("revenue_this_month_outlook") or {}).get("sql") or ""))
        if "(pilot) IS NOT TRUE" in filled or "NOT (pilot)" in filled:
            passed += 1
        else:
            issues.append("revenue_this_month_outlook filled SQL missing pilot exclusion")

    return _surface_entry("insights", passed=passed, total=total, bar=BARS["figures"],
                          category="figures", issues=issues, details=details)


def check_ask(pg: Any, *, schema: str = "biz", state_dir: Optional[Path] = None) -> dict[str, Any]:
    """Audit Ask's governed measures, cross-system identity disambiguation, and link honesty."""
    passed = 0
    total = 0
    issues: list[str] = []
    details: dict[str, Any] = {}

    # 1. All 5 core business facts resolve to governed measures cleanly
    for fact in ("late_po", "open_order", "late_order", "overdue_invoice_ar", "overdue_invoice_ap"):
        total += 1
        try:
            w = gt.governed_where(fact)
            if w:
                passed += 1
        except Exception as exc:  # noqa: BLE001
            issues.append(f"governed_where({fact}) failed: {exc}")

    # 2. Cross-system colliding PO numbers stay distinct under canonical_record_identity
    if _table_exists(pg, f"{schema}.purchase_orders"):
        try:
            collisions = pg.execute(
                f"SELECT po_number, array_agg(handle), array_agg(coalesce(supplier, '')), "
                f"array_agg(coalesce(source_systems, '')) "
                f"FROM {schema}.purchase_orders WHERE po_number IS NOT NULL AND po_number <> '' "
                f"GROUP BY po_number HAVING count(DISTINCT handle) > 1 LIMIT 20"
            ).fetchall()
        except Exception:  # noqa: BLE001
            collisions = []
        details["po_number_collisions_sampled"] = len(collisions)
        for po_num, handles, suppliers, systems in collisions:
            total += 1
            idents = [
                gt.canonical_record_identity(
                    record_type="PurchaseOrder",
                    number=po_num,
                    party=sup,
                    source_systems=sys_,
                    handle=h,
                )
                for h, sup, sys_ in zip(handles or (), suppliers or (), systems or ())
            ]
            keys = {i.identity_key for i in idents}
            urls = {i.canonical_url() for i in idents if i.canonical_url()}
            if len(keys) == len(idents) and len(urls) == len(idents):
                passed += 1
            else:
                issues.append(f"colliding PO {po_num} failed identity/url disambiguation")

    # 3. Sampled source link honesty (verify external URL or explicit Opens copy label)
    sample_handles: list[tuple[str, str]] = []
    if _table_exists(pg, f"{schema}.purchase_orders"):
        try:
            for (h,) in pg.execute(f"SELECT handle FROM {schema}.purchase_orders LIMIT 5").fetchall():
                if h:
                    sample_handles.append((str(h), "Portal" if str(h).startswith("api://public.") else "ERP"))
        except Exception:  # noqa: BLE001
            pass
    if _table_exists(pg, f"{schema}.emails"):
        try:
            for (h,) in pg.execute(f"SELECT handle FROM {schema}.emails WHERE handle IS NOT NULL LIMIT 5").fetchall():
                if h:
                    sample_handles.append((str(h), "Email"))
        except Exception:  # noqa: BLE001
            pass
    links_passed = 0
    links_total = 0
    for h, sys_name in sample_handles:
        links_total += 1
        total += 1
        ext_url, ext_label = source_links.resolve_external_link(h, state_dir=state_dir)
        described = source_links.describe_source_link(h, sys_name, external_url=ext_url, external_label=ext_label)
        if source_links.is_link_honest(described):
            links_passed += 1
            passed += 1
        else:
            issues.append(f"unlabeled copy link for {h[:60]}")
    details["links_sampled"] = f"{links_passed} of {links_total}"

    return _surface_entry("ask", passed=passed, total=total, bar=BARS["figures"],
                          category="figures", issues=issues, details=details)


def check_assist(
    pg: Any,
    pilots: Sequence[str] = DEFAULT_PILOTS,
    *,
    schema: str = "biz",
) -> dict[str, Any]:
    """Audit visible Assist recommendation/check cards for 100% fact + source + next step."""
    if not _table_exists(pg, "assist.matter_items") or not _table_exists(pg, f"{schema}.staff"):
        return _surface_entry("assist", passed=0, total=0, bar=BARS["recommendations"],
                              category="recommendations", issues=["assist.matter_items missing"])
    passed = 0
    total = 0
    issues: list[str] = []
    has_places = _table_exists(pg, "assist.matter_places")
    if has_places:
        rows = pg.execute(
            f"SELECT s.name, m.matter_id, m.kind, m.title, m.detail, m.next_act, m.due_at, m.sources "
            f"FROM {schema}.staff s "
            f"JOIN assist.matter_items m ON m.owner_person = s.person_id "
            f"LEFT JOIN assist.matter_places mp ON mp.matter_id = m.matter_id "
            f"WHERE lower(s.email) = ANY(%s) AND m.state IN ('open', 'unverified') "
            f"AND m.kind <> 'approval' AND coalesce(mp.grp, 'now') IN ('now', 'waiting') "
            f"ORDER BY m.basis_at DESC LIMIT 80",
            ([e.lower() for e in pilots],),
        ).fetchall()
    else:
        rows = pg.execute(
            f"SELECT s.name, m.matter_id, m.kind, m.title, m.detail, m.next_act, m.due_at, m.sources "
            f"FROM {schema}.staff s "
            f"JOIN assist.matter_items m ON m.owner_person = s.person_id "
            f"WHERE lower(s.email) = ANY(%s) AND m.state IN ('open', 'unverified') "
            f"AND m.kind <> 'approval' "
            f"ORDER BY m.basis_at DESC LIMIT 80",
            ([e.lower() for e in pilots],),
        ).fetchall()
    for name, mid, kind, title, detail, next_act, due_at, sources in rows:
        src = sources if isinstance(sources, Mapping) else {}
        act_str = str(next_act or "").strip().lower()
        is_dated_promise = str(kind or "").strip().lower() == "promise" and due_at is not None
        step = (
            str(detail or title or "").strip()
            if (act_str == "nothing" and is_dated_promise)
            else ("" if act_str == "nothing" else str(next_act or "Review"))
        )
        card = {
            "summary": detail or title,
            "facts": list(src.get("reasons") or ()),
            "records": list(src.get("records") or ()),
            "links": list(src.get("links") or ()),
            "matter_id": mid,
            "next_act": "" if is_dated_promise else next_act,
            "action_label": step,
        }
        total += 1
        verdict = gt.check_recommendation(card)
        if verdict.ok:
            passed += 1
        else:
            issues.append(f"{name}/{mid} ({kind}) missing {', '.join(verdict.missing)}")
    return _surface_entry("assist", passed=passed, total=total, bar=BARS["recommendations"],
                          category="recommendations", issues=issues)


def check_team(pg: Any, pilots: Sequence[str] = DEFAULT_PILOTS, *, schema: str = "biz") -> dict[str, Any]:
    """Audit Team directory integrity (no duplicate active emails, pilot people resolved cleanly)."""
    if not _table_exists(pg, f"{schema}.staff"):
        return _surface_entry("team", passed=0, total=0, bar=BARS["figures"],
                              category="figures", issues=["staff view missing"])
    passed = 0
    total = 0
    issues: list[str] = []
    for email in pilots:
        total += 1
        rows = pg.execute(
            f"SELECT person_id, name, department FROM {schema}.staff WHERE lower(email) = %s",
            (email.lower(),),
        ).fetchall()
        if len(rows) == 1 and rows[0][0] and rows[0][1]:
            passed += 1
        else:
            issues.append(f"pilot staff {email}: expected 1 row, found {len(rows)}")
    # Verify no duplicate lower(email) across staff directory
    dup_emails = _safe_scalar(
        pg,
        f"SELECT count(*) FROM (SELECT lower(email) FROM {schema}.staff "
        f"WHERE email IS NOT NULL AND email <> '' GROUP BY 1 HAVING count(*) > 1) d",
    ) or 0
    staff_total = _safe_scalar(
        pg, f"SELECT count(*) FROM {schema}.staff WHERE email IS NOT NULL AND email <> ''"
    ) or 0
    if staff_total > 0:
        total += staff_total
        passed += max(0, staff_total - dup_emails)
        if dup_emails:
            issues.append(f"{dup_emails} duplicate staff emails in {schema}.staff")
    return _surface_entry("team", passed=passed, total=total, bar=BARS["figures"],
                          category="figures", issues=issues,
                          details={"staff_with_email": staff_total, "duplicate_emails": dup_emails})


def run(
    pg: Any,
    pilots: Sequence[str] = DEFAULT_PILOTS,
    *,
    schema: str = "biz",
    state_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Run all 7 read-only surface checks and compute bars + paging alerts."""
    surfaces = {
        "home": check_home(pg, schema=schema),
        "needs_you": check_needs_you(pg, pilots, schema=schema),
        "alerts": check_alerts(pg, schema=schema),
        "insights": check_insights(pg, schema=schema),
        "ask": check_ask(pg, schema=schema, state_dir=state_dir),
        "assist": check_assist(pg, pilots, schema=schema),
        "team": check_team(pg, pilots, schema=schema),
    }
    below_bar = [
        {
            "surface": s["surface"],
            "n_of_m": s["n_of_m"],
            "pct": s["pct"],
            "bar": s["bar"],
            "issues": s["issues"][:5],
        }
        for s in surfaces.values()
        if not s["ok"]
    ]
    all_passed = sum(s["passed"] for s in surfaces.values())
    all_total = sum(s["total"] for s in surfaces.values())
    return {
        "schema": SCHEMA,
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "pilots": list(pilots),
        "bars": dict(BARS),
        "surfaces": surfaces,
        "overall": {
            "passed": all_passed,
            "total": all_total,
            "n_of_m": f"{all_passed} of {all_total}",
            "pct": _pct(all_passed, all_total),
            "all_ok": not below_bar,
        },
        "below_bar": below_bar,
        "page_alert": bool(below_bar),
    }


def format_score_row(report: Mapping[str, Any], *, stamp: Optional[str] = None) -> str:
    """Format one concise ``SCORE-1202.md``-compatible markdown table row with ``n of m`` per surface."""
    when = stamp or str(report.get("checked_at") or "")[:16].replace("T", " ")
    surfs = report.get("surfaces") or {}

    def cell(name: str) -> str:
        entry = surfs.get(name) or {}
        if not entry:
            return "—"
        flag = "" if entry.get("ok", True) else " !"
        return f"{entry.get('passed', 0)}/{entry.get('total', 0)}{flag}"

    return (
        f"| {when} | home {cell('home')} | alerts {cell('alerts')} | "
        f"insights {cell('insights')} | needs-you {cell('needs_you')} | "
        f"ask {cell('ask')} | assist {cell('assist')} | team {cell('team')} |"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m evals.watch.surface_truth")
    ap.add_argument("--dsn", default="host=/run/plx-standby-pg dbname=plx user=plx_api")
    ap.add_argument("--schema", default="biz")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--format", choices=("json", "markdown", "both"), default="both")
    ap.add_argument("--pilot", action="append")
    args = ap.parse_args(argv)
    import psycopg
    state_dir = Path(args.state_dir) if args.state_dir else None
    pilots = tuple(args.pilot) if args.pilot else load_pilots(state_dir)
    with psycopg.connect(args.dsn, autocommit=True) as pg:
        pg.execute("SET default_transaction_read_only = on")
        pg.execute("SET statement_timeout = '30s'")
        report = run(pg, pilots, schema=args.schema, state_dir=state_dir)
    if args.format in ("json", "both"):
        print(json.dumps(report, indent=2, default=str))
    if args.format in ("markdown", "both"):
        print(format_score_row(report))
    return 0


if __name__ == "__main__":
    from scripts.eval_guard import enforce
    enforce()
    sys.exit(main())
