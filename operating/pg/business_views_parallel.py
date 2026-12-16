"""A refresh's business views built side by side (``business_views.refresh``): every view
whose inputs moved is rebuilt whole, and one after the other they took 29 min a run on
11-18 (sales_invoice_lines 426 s, sales_orders 271 s, sales_order_lines 207 s, customer and
supplier balances 203 s and 128 s, ...), so the 30-minute timer ran back to back all day.

The stale business views are split over ``PLX_BIZ_VIEW_WORKERS`` processes (default 4),
longest first by each view's last build time (``biz.state.seconds``; a view never timed
goes first), each process building its views in the refresh's own order with its own reader
(``business_views.build``: a view failing keeps its old table and never stops the views
after it). Views that share a reader memo in one process still share it; across processes
a memo is read once per process; each link type is read once per refresh by whichever
process asks first and shared through the run's folder (``link_share``). The communications tables (``View.fill``) are built after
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


# A worker's memory (12-10): the views' rows are made in Python from the records each reads
# (sales_orders' records alone ~1.8 GB), so one worker holds ~4-5 GB at a heavy view. Two such
# side by side passed the unit's MemoryHigh (8 GB): the kernel then held both at ~0.1% of a
# core (memory pressure "full" ~80%), no statement ran for 10+ min, and the watchdog stopped
# nine runs in a row, each losing its views in progress. So each view's peak is measured in
# its worker (``worker_peak_mb`` in ``biz.state.notes``, set by ``build_many``) and a refresh
# runs only as many workers as the largest peaks fit in the unit's memory budget
# (``fitting_workers``).
PEAK_NOTE = "worker_peak_mb"
_CGROUP_ROOT = "/sys/fs/cgroup"


def reset_peak() -> bool:
    """Start this process's peak memory (VmHWM) again from its present size (Linux
    ``clear_refs`` 5); False when it cannot (then ``peak_mb`` is the process's peak so far:
    larger, never smaller, than the view's)."""
    try:
        with open("/proc/self/clear_refs", "w") as f:
            f.write("5")
        return True
    except OSError:
        return False


def peak_mb() -> int | None:
    """This process's peak resident memory (VmHWM) in MB; None when unreadable."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def memory_budget_mb(root: str = _CGROUP_ROOT, cgroup_file: str = "/proc/self/cgroup"
                     ) -> tuple[int | None, str]:
    """(MB, where) still available for additional workers under memory.high (else
    memory.max): the least, over the unit and each slice above it, of that bound less what
    the level holds (``ontology.cgroup_room``: anonymous, shared and active file pages, the
    one definition the delta sizes its workers by too; a sibling's cold file cache is
    reclaimed first and is not held against the views). (None, why) when no limit can be
    read."""
    from pathlib import Path
    from ontology import cgroup_room
    left, where = cgroup_room.room("high", cgroup_file=Path(cgroup_file), root=Path(root))
    if left is None:
        try:
            with open(cgroup_file) as f:
                path = next((ln.strip()[3:] for ln in f if ln.startswith("0::")), None)
        except OSError as exc:
            return None, f"no cgroup: {type(exc).__name__}"
        return None, (f"no memory.high or memory.max set on {path}" if path
                      else "no cgroup v2 path")
    return max(0, left) // (1024 * 1024), where


def fitting_plan(configured: int, names: Sequence[str], peaks: Mapping[str, Any],
                 budget_mb: int | None, seconds: Mapping[str, Any] | None = None
                 ) -> tuple[list[list[str]], str]:
    """(groups, why): ``names`` in at most ``configured`` worker groups whose views running
    at once fit ``budget_mb``. Groups run side by side, each its views in turn, so at most
    one view per group runs at a time: the plan fits when the largest peak of each group
    summed over the groups fits. The views too large to run beside the others (largest
    first, a paired view with its pair) share one group, one after another, and the rest are
    planned by time over the other groups (:func:`plan`); with no such split, fewer workers
    are tried, down to one. 12-15: the refresh's two largest views (7.7 GB each) never fit
    side by side beside the delta, so every view ran in one process (89 min); one after the
    other in one group, every other view runs beside them.

    A view not measured yet (or with a peak that is not a positive number) counts as the
    largest measured one; none measured: one worker until they are (two unmeasured heavy
    views side by side are what stopped the runs). No budget: ``configured`` (said)."""
    seconds = seconds or {}

    def measured(n: str) -> int | None:
        p = peaks.get(n)
        ok = isinstance(p, (int, float)) and not isinstance(p, bool) and p > 0
        return int(p) if ok else None
    if budget_mb is None:
        return plan(names, seconds, configured), "no memory budget: workers as configured"
    known = [p for p in map(measured, names) if p is not None]
    if not known:
        return plan(names, seconds, 1), "no view's peak measured yet: one worker until they are"
    unmeasured = sum(1 for n in names if measured(n) is None)
    said = f" ({unmeasured} not measured, counted as {max(known)} MB)" if unmeasured else ""
    size = {n: measured(n) or max(known) for n in names}
    order = {n: i for i, n in enumerate(names)}
    units = _units(names)
    unit_peak = {tuple(u): max(size[n] for n in u) for u in units}
    by_peak = sorted(units, key=lambda u: (-unit_peak[tuple(u)], order[u[0]]))
    for n in range(min(configured, len(units)), 1, -1):
        top = sorted(unit_peak.values(), reverse=True)
        if sum(top[:n]) <= budget_mb:
            return (plan(names, seconds, n),
                    f"the {n} largest peaks ({sum(top[:n])} MB) fit in {budget_mb} MB{said}")
        heavy: list[list[str]] = []
        rest = list(by_peak)
        while rest:
            lead = unit_peak[tuple(heavy[0])] if heavy else 0
            beside = sorted((unit_peak[tuple(u)] for u in rest), reverse=True)[:n - 1]
            if heavy and lead + sum(beside) <= budget_mb:
                break
            heavy.append(rest.pop(0))
        if heavy and rest:
            lead = unit_peak[tuple(heavy[0])]
            beside = sorted((unit_peak[tuple(u)] for u in rest), reverse=True)[:n - 1]
            one = sorted((v for u in heavy for v in u), key=order.__getitem__)
            others = [v for u in rest for v in u]
            kept = set(others)
            groups = [one] + plan([v for v in names if v in kept], seconds, n - 1)
            return groups, (f"{n} workers: {len(one)} view(s) too large to run beside each "
                            f"other in one group, one after another (at most {lead} MB), "
                            f"beside {sum(beside)} MB: {lead + sum(beside)} MB fit in "
                            f"{budget_mb} MB{said}")
    top = sorted(unit_peak.values(), reverse=True)
    return (plan(names, seconds, 1),
            f"the 2 largest peaks ({sum(top[:2])} MB) pass {budget_mb} MB: 1 worker(s){said}")


def fitting_workers(configured: int, names: Sequence[str], peaks: Mapping[str, Any],
                    budget_mb: int | None) -> tuple[int, str]:
    """(workers, why) of :func:`fitting_plan`."""
    groups, why = fitting_plan(configured, names, peaks, budget_mb)
    return max(1, len(groups)), why


def _units(names: Sequence[str]) -> list[list[str]]:
    """``names`` as plan units: paired views (:data:`PAIRED_VIEWS`, both present) together,
    in ``names``' order, then each other view alone."""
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
    return units


def plan(names: Sequence[str], seconds: Mapping[str, Any], workers: int) -> list[list[str]]:
    """``names`` in at most ``workers`` groups of about equal time: paired views
    (:data:`PAIRED_VIEWS`, only when both members are in ``names``) are kept together and
    adjacent in one worker so they share ``Reader._memo``; units are packed longest first
    (a unit with an untimed view counts as longest) to the least loaded group, ordered by
    each unit's first appearance in ``names``. Empty groups are left out."""
    if not names:
        return []
    order = {n: i for i, n in enumerate(names)}
    units = _units(names)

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
           digest: str | None, link_folder: str | None = None, seen: int | None = None
           ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """One process's views on a shared ``Reader`` (``_each``)."""
    from operating.pg import business_views as bv
    bv._stop_on_term()
    return _each(dsn, names, schema, as_of, digest, link_folder, seen)


def _each(dsn: str, names: Sequence[str], schema: Any, as_of: dt.date | None,
          digest: str | None, link_folder: str | None = None, seen: int | None = None
          ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build ``names`` in order on one shared ``Reader`` (``business_views.build_many``) so
    co-located views reuse ``Reader._memo`` while still isolating per-view failures: returns
    (what was built, each failed view's ``"<Type>: <message>"``, its old table kept)."""
    from operating.pg import business_views as bv
    if not names:
        return [], {}
    try:
        return bv.build_many(dsn, list(names), schema=schema, as_of=as_of, digest=digest,
                             link_folder=link_folder, seen=seen)
    except Exception as exc:  # noqa: BLE001 - connection / setup failure: every view failed
        text = f"{type(exc).__name__}: {str(exc)[:800]}"
        return [], {n: text for n in names}


BUILD_FAILED = "views not built (old tables kept): "   # business_views.build's message


def build(dsn: str, names: Sequence[str], *, schema: Any = None,
          as_of: dt.date | None = None, digest: str | None = None,
          seconds: Mapping[str, Any] | None = None,
          workers: int | None = None, peaks: Mapping[str, Any] | None = None,
          budget: tuple[int | None, str] | None = None,
          link_folder: str | None = None, seen: int | None = None
          ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """``business_views.build`` of ``names``, the business views side by side (module
    doc), then the communications tables here, each view on its own: (what was built, each
    failed view's ``"<Type>: <message>"``). Never raises for a view's failure; a worker
    process that died fails each of its views with that reason. ``peaks``: each view's
    measured worker peak (MB); the workers are as many as fit in ``budget`` (the unit's
    memory, ``memory_budget_mb``: read here when None) by ``fitting_workers``, said on
    stderr. ``link_folder`` and ``seen``: the refresh's shared link rows and the feed mark
    taken before them (``build_many``), handed to every process."""
    import json
    import sys
    from operating.pg import business_views as bv
    workers = view_workers() if workers is None else workers
    plain = [n for n in names if getattr(bv.VIEWS[n], "fill", None) is None]
    comms = [n for n in names if n not in plain]
    groups: list[list[str]] = []
    if workers > 1 and len(plain) > 1:
        mb, where = memory_budget_mb() if budget is None else budget
        configured = workers
        groups, why = fitting_plan(configured, plain, peaks or {}, mb, seconds)
        workers = max(1, len(groups))
        print(json.dumps({"view_workers": {"configured": configured, "used": workers,
                                           "memory_budget_mb": mb, "budget_from": where,
                                           "why": why, "groups": groups}}),
              file=sys.stderr, flush=True)
    if workers < 2 or len(plain) < 2:
        ordered = plan(plain, seconds or {}, 1)[0] if len(plain) >= 2 else plain
        return _each(dsn, ordered + comms, schema, as_of, digest, link_folder, seen)
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    if bv.SCHEMA != bv.SERVED_SCHEMA:
        # a scratch schema is made here once, before the processes (each also ensures it,
        # one at a time): made in every process at once, all but one failed on its name
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as write:
            bv.ensure_scratch_schema(write)
    out: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
    # spawn: a child never inherits this process's open connections (the refresh lock's)
    from ontology import parent_watch
    # each worker ends with this process (a killed refresh leaves no build running on)
    with ProcessPoolExecutor(len(groups), mp_context=multiprocessing.get_context("spawn"),
                             **parent_watch.pool_init()) as pool:
        futures = [pool.submit(_group, dsn, g, schema, as_of, digest, link_folder, seen)
                   for g in groups]
        for group, future in zip(groups, futures):
            try:
                got, errors = future.result()
            except Exception as exc:  # noqa: BLE001 - a process that died: its views failed
                reason = f"{type(exc).__name__}: {str(exc)[:300]}"
                got, errors = [], {n: reason for n in group}
            out.extend(got)
            failed.update(errors)
    if comms:
        got, errors = _each(dsn, comms, schema, as_of, digest, link_folder, seen)
        out.extend(got)
        failed.update(errors)
    return out, failed
