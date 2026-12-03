"""A refresh's business views built side by side (``business_views.refresh``): every view
whose inputs moved is rebuilt whole, and one after the other they took 29 min a run on
11-18 (sales_invoice_lines 426 s, sales_orders 271 s, sales_order_lines 207 s, customer and
supplier balances 203 s and 128 s, ...), so the 30-minute timer ran back to back all day.

The stale business views are split over ``PLX_BIZ_VIEW_WORKERS`` processes (default 4),
longest first by each view's last build time (``biz.state.seconds``; a view never timed
goes first), each process building its views in the refresh's own order with its own reader
(``business_views.build``: a view failing keeps its old table and never stops the views
after it). Views that share a reader memo in one process still share it; across processes
a memo is read once per process. The communications tables (``View.fill``) are built after
every business view, in this process, as before (their rows name the business rows). The
access and column classes are allocated under a table lock (``access_ids``), so builds side
by side never collide. One worker, or one view: built here, as before.
"""
from __future__ import annotations

import datetime as dt
import os
from typing import Any, Mapping, Sequence

VIEW_WORKERS_DEFAULT = 4

# Paired views that share an expensive upstream table scan via ``Reader._memo``:
# when BOTH members of a pair are in the due set, ``plan`` co-locates them adjacently
# in one worker so the shared ``Reader`` scans the upstream records and links ONCE
# instead of TWICE, and evicts the memo as soon as the pair finishes.
PAIRED_VIEWS: tuple[tuple[str, str], ...] = (
    ("sales_orders", "sales_order_lines"),
    ("sales_invoices", "sales_invoice_lines"),
    ("receivable_documents", "customer_balances"),
    ("supplier_invoices", "supplier_balances"),
    ("purchase_orders", "purchase_order_lines"),
    ("lots", "receipt_lines"),
    ("products", "stock"),
)


def view_workers() -> int:
    """``PLX_BIZ_VIEW_WORKERS``, else ``VIEW_WORKERS_DEFAULT``. Not a positive whole number:
    refused, never read as one."""
    raw = os.environ.get("PLX_BIZ_VIEW_WORKERS", "").strip()
    if not raw:
        return VIEW_WORKERS_DEFAULT
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n < 1:
        raise RuntimeError(f"PLX_BIZ_VIEW_WORKERS must be a positive whole number, not {raw!r}")
    return n


def plan(names: Sequence[str], seconds: Mapping[str, Any], workers: int) -> list[list[str]]:
    """``names`` in at most ``workers`` groups of about equal time: paired views
    (:data:`PAIRED_VIEWS`, only when both members are in ``names``) are kept together and
    adjacent in one worker so they share ``Reader._memo``; units are packed longest first
    (a unit with an untimed view counts as longest) to the least loaded group, ordered by
    each unit's first appearance in ``names``. Empty groups are left out."""
    if not names:
        return []
    order = {n: i for i, n in enumerate(names)}
    present = set(names)
    units: list[list[str]] = []
    paired: set[str] = set()
    for a, b in PAIRED_VIEWS:
        if a in present and b in present and a not in paired and b not in paired:
            units.append(sorted([a, b], key=order.__getitem__))
            paired.update((a, b))
    for n in names:
        if n not in paired:
            units.append([n])

    def took(name: str) -> float:
        value = seconds.get(name)
        return float(value) if isinstance(value, (int, float)) and value >= 0 else float("inf")

    def unit_took(unit: Sequence[str]) -> float:
        costs = [took(n) for n in unit]
        return float("inf") if any(c == float("inf") for c in costs) else sum(costs)

    groups: list[list[list[str]]] = [[] for _ in range(max(1, min(workers, len(units))))]
    load = [0.0] * len(groups)
    for unit in sorted(units, key=lambda u: (-unit_took(u), order[u[0]])):
        i = min(range(len(groups)), key=lambda k: (load[k], k))
        groups[i].append(unit)
        cost = unit_took(unit)
        load[i] += cost if cost != float("inf") else 1e9
    return [
        [n for u in sorted(g, key=lambda u: order[u[0]]) for n in u]
        for g in groups if g
    ]


def _group(dsn: str, names: list[str], schema: Any, as_of: dt.date | None,
           digest: str | None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """One process's views on a shared ``Reader`` (``_each``)."""
    from operating.pg import business_views as bv
    bv._stop_on_term()
    return _each(dsn, names, schema, as_of, digest)


def _each(dsn: str, names: Sequence[str], schema: Any, as_of: dt.date | None,
          digest: str | None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build ``names`` in order on one shared ``Reader`` (``business_views.build_many``) so
    co-located views reuse ``Reader._memo`` while still isolating per-view failures: returns
    (what was built, each failed view's ``"<Type>: <message>"``, its old table kept)."""
    from operating.pg import business_views as bv
    if not names:
        return [], {}
    try:
        return bv.build_many(dsn, list(names), schema=schema, as_of=as_of, digest=digest)
    except Exception as exc:  # noqa: BLE001 - connection / setup failure: every view failed
        text = f"{type(exc).__name__}: {str(exc)[:800]}"
        return [], {n: text for n in names}


BUILD_FAILED = "views not built (old tables kept): "   # business_views.build's message


def build(dsn: str, names: Sequence[str], *, schema: Any = None,
          as_of: dt.date | None = None, digest: str | None = None,
          seconds: Mapping[str, Any] | None = None,
          workers: int | None = None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """``business_views.build`` of ``names``, the business views side by side (module
    doc), then the communications tables here, each view on its own: (what was built, each
    failed view's ``"<Type>: <message>"``). Never raises for a view's failure; a worker
    process that died fails each of its views with that reason."""
    from operating.pg import business_views as bv
    workers = view_workers() if workers is None else workers
    plain = [n for n in names if getattr(bv.VIEWS[n], "fill", None) is None]
    comms = [n for n in names if n not in plain]
    if workers < 2 or len(plain) < 2:
        ordered = plan(plain, seconds or {}, 1)[0] if len(plain) >= 2 else plain
        return _each(dsn, ordered + comms, schema, as_of, digest)
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    if bv.SCHEMA != bv.SERVED_SCHEMA:
        # a scratch schema is made here once, before the processes (each also ensures it,
        # one at a time): made in every process at once, all but one failed on its name
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as write:
            bv.ensure_scratch_schema(write)
    groups = plan(plain, seconds or {}, workers)
    out: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
    # spawn: a child never inherits this process's open connections (the refresh lock's)
    from ontology import parent_watch
    # each worker ends with this process (a killed refresh leaves no build running on)
    with ProcessPoolExecutor(len(groups), mp_context=multiprocessing.get_context("spawn"),
                             **parent_watch.pool_init()) as pool:
        futures = [pool.submit(_group, dsn, g, schema, as_of, digest) for g in groups]
        for group, future in zip(groups, futures):
            try:
                got, errors = future.result()
            except Exception as exc:  # noqa: BLE001 - a process that died: its views failed
                reason = f"{type(exc).__name__}: {str(exc)[:300]}"
                got, errors = [], {n: reason for n in group}
            out.extend(got)
            failed.update(errors)
    if comms:
        got, errors = _each(dsn, comms, schema, as_of, digest)
        out.extend(got)
        failed.update(errors)
    return out, failed
