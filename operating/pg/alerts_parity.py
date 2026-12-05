"""Record-level parity of the alert rules (``operating.pg.alerts``) against the old engine's
open gaps, split out of ``alerts`` for size; ``alerts.parity`` calls it. Read only."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Sequence

from operating.pg import business_views as bv
from operating.pg.alerts import (COMMS_COLS, OUT_COLS, RULE_STATEMENT_MS, RULES, _schema,
                                 rule_sql)

# The old engine's gap kinds each rule replaces (its ``ported`` detector's output).
OLD_KINDS: dict[str, tuple[str, ...]] = {
    "po_late": ("late_po", "po_late"), "customer_order_late": ("late_customer_order",),
    "lot_on_hold": ("lot_on_hold",), "price_below_cost": ("price_below_cost",),
    "price_below_typical": ("price_below_typical",),
    "customer_price_drop": ("customer_price_drop",),
    "customer_demand_drop": ("customer_demand_drop",)}


def parity(conn: Any, inbox: str | Path, names: Sequence[str] | None = None, *,
           schema: str | None = None, day: str | None = None, sample: int = 40
           ) -> dict[str, dict[str, Any]]:
    """Record-level parity of each rule against the old engine's open gaps (the gap inbox,
    opened read-only): every old gap object -> the row of the rule's table holding it
    (``lineage``), compared with the rule's current handles. READ ONLY on both sides (the
    rule's SELECT runs in a read-only transaction; nothing is written). A gap object no
    row holds is counted (``old_not_in_model``), never matched by guess."""
    import sqlite3
    s = _schema(schema)
    when = day or bv.today().isoformat()
    unknown = sorted(set(names or ()) - set(OLD_KINDS))
    if unknown:
        raise ValueError(f"no old kinds for: {', '.join(unknown)}")
    db = sqlite3.connect(f"file:{Path(inbox)}?mode=ro", uri=True)
    out: dict[str, dict[str, Any]] = {}
    try:
        for name in names or list(OLD_KINDS):
            rule, kinds = RULES[name], OLD_KINDS[name]
            old = sorted({o for (o,) in db.execute(
                "SELECT object_id FROM gaps WHERE state = 'open' AND kind IN (%s)"
                % ",".join("?" * len(kinds)), kinds)})
            started = time.monotonic()
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute(f"SET LOCAL statement_timeout = {int(RULE_STATEMENT_MS)}")
                cols = COMMS_COLS if rule.comms else OUT_COLS
                new = {h for (h,) in conn.execute(
                    "SELECT DISTINCT q.handle FROM (" + rule_sql(rule, s, when) + ") AS q("
                    + ", ".join(cols) + ")").fetchall()}
                secs = round(time.monotonic() - started, 2)
                held = dict(conn.execute(
                    f"SELECT o, l.handle FROM {s}.lineage l, unnest(l.object_ids) o "
                    "WHERE l.view = %s AND o = ANY(%s)", (rule.table, old)).fetchall())
                skipped = ({str(k): int(n) for k, n in conn.execute(
                    rule_sql(rule, s, when, rule.skips)).fetchall()} if rule.skips else None)
            old_h = {held[o] for o in old if o in held}
            out[name] = {"seconds": secs, "new": len(new), "old_open": len(old),
                         "old_in_model": len(old_h),
                         "old_not_in_model": sum(1 for o in old if o not in held),
                         "both": len(new & old_h), "new_only": len(new - old_h),
                         "old_only": len(old_h - new), "skipped": skipped,
                         "new_only_handles": sorted(new - old_h)[:sample],
                         "old_only_handles": sorted(old_h - new)[:sample]}
    finally:
        db.close()
    return out
