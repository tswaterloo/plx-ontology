"""The refresh's catch-up of stored measure values (``biz.measure_values``), split out of
``business_views`` for size: which views' measures are stale, and building them again after
a refresh. Behaviour is unchanged; ``business_views`` re-exports both names."""
from __future__ import annotations

import datetime as dt
import json
import sys
from typing import Any, Sequence


def _schema() -> str:
    from operating.pg import business_views
    return business_views.SCHEMA


def _stale_measure_views(meta: Any) -> set[str]:
    """Views whose servable catalogue measures are missing from ``biz.measure_values`` or
    have a stored ``as_of`` older than the view's ``biz.state.built_at``."""
    try:
        if meta.execute(f"SELECT to_regclass('{_schema()}.measure_values')").fetchone()[0] is None:
            return set()
        if meta.execute(f"SELECT to_regclass('{_schema()}.state')").fetchone()[0] is None:
            return set()
        from operating import measures
        from operating.pg import measure_values as mv
        built: dict[str, dt.datetime] = {}
        for view_name, built_at in meta.execute(
            f"SELECT view, built_at FROM {_schema()}.state WHERE built_at IS NOT NULL"
        ).fetchall():
            try:
                parsed = dt.datetime.fromisoformat(str(built_at).replace("Z", "+00:00"))
                built[str(view_name)] = parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
            except ValueError:
                continue
        if not built:
            return set()
        stored: dict[tuple[str, str], dt.datetime] = {}
        # a build stamps each measure (``measure_values.STAMPS``) and writes only the rows
        # that moved: the stamp is when it was built
        stamps = meta.execute(f"SELECT to_regclass('{_schema()}.{mv.STAMPS}')").fetchone()[0]
        for mname, ver, as_of in meta.execute(
            f"SELECT measure, version, max(as_of) FROM {_schema()}.measure_values GROUP BY 1, 2"
            + ("" if stamps is None else f" UNION ALL SELECT measure, version, as_of FROM "
               f"{_schema()}.{mv.STAMPS}")
        ).fetchall():
            if isinstance(as_of, dt.datetime):
                as_of = as_of if as_of.tzinfo else as_of.replace(tzinfo=dt.timezone.utc)
                key = (str(mname), str(ver))
                stored[key] = max(as_of, stored.get(key, as_of))
        stale: set[str] = set()
        for mname, entry in measures.measures().items():
            view_name = str(entry.get("view") or "")
            if not view_name or view_name not in built or entry.get("source"):
                continue
            if mv.servable(entry, "class") is not None:
                continue
            as_of = stored.get((mname, measures.version(entry)))
            if as_of is None or (built[view_name] - as_of).total_seconds() > 60.0:
                stale.add(view_name)
        return stale
    except Exception:  # noqa: BLE001 - best-effort catch-up; never blocks refresh
        return set()


def _measure_values(dsn: str, meta: Any, views: Sequence[str], out: dict[str, Any]) -> None:
    """``measure_values.build`` of the measures whose view was made again this run, once
    migration 0061 made the table; its failure is said in the run's output and the journal
    and never stops the refresh (the old rows keep their as_of)."""
    if meta.execute(f"SELECT to_regclass('{_schema()}.measure_values')").fetchone()[0] is None:
        return
    from operating import measures
    names = [n for n, m in measures.measures().items() if m["view"] in set(views)]
    if not names:
        return
    from operating.pg import measure_values
    try:
        got = measure_values.build(dsn, dsn, names)
    except Exception as exc:  # noqa: BLE001 - said; the views are built
        out["measure_values_failed"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"measure_values_failed": out["measure_values_failed"]}),
              file=sys.stderr, flush=True)
        return
    out["measure_values"] = {n: g.get("rows", g.get("served", g.get("error")))
                             for n, g in got.items()}
    bad = sorted(n for n, g in got.items() if "check" in g and not g["check"]["equal"])
    if bad:   # stored and statement differ in one snapshot: said, an alarm reads it
        out["measure_values_unequal"] = bad
        print(json.dumps({"measure_values_unequal": bad}), file=sys.stderr, flush=True)
