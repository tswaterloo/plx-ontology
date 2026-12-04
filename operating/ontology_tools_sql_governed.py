"""The measures' stated exclusions told to a plx.sql statement written by hand (split from
``ontology_tools_sql``: its size cap). A statement over a view the measures govern that
decides none of an exclusion's columns is told it once in the reader's meanings window
(``SqlTool._told``), from the one registry (``measures.governed_exclusions``)."""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Mapping, Sequence

from operating import measures as measures_mod
from operating import sql_work
from operating.ontology_tools_sql_rows import _actor_key
from operating.pg import business_views as bv

LOG = logging.getLogger("operating.ontology_tools_sql")


def part(tool: Any, sql: str, views: Sequence[str], actor: Any) -> Mapping[str, Any]:
    """``{"governed": [...]}`` for a result, or nothing when no exclusion is undecided."""
    found = governed(tool, sql, views, actor)
    return {"governed": found} if found else {}


def governed(tool: Any, sql: str, views: Sequence[str], actor: Any) -> list[dict[str, Any]]:
    """The measures' exclusions (``measures.governed_exclusions``) a statement over
    their view does not decide: no WHERE condition of it names the exclusion's column
    (``sql_work.work``; a statement it cannot read decides none). Each is said once to
    a reader in the meanings' window, with what to do: a count, total or list by hand
    leaves those rows out as the measure does and says them beside (h18 12-03: a raw
    revenue sum held 970,679.49 CAD of BC pilot invoices the revenue measure leaves out;
    h19: the two pilot late POs were left out unnamed). Reads no data."""
    try:
        work = sql_work.work(sql, views)
    except Exception:  # noqa: BLE001 - an unreadable statement decides no exclusion
        LOG.warning("statement unreadable for exclusions", exc_info=True)
        work = None
    filters = [str(f.get("text") or "") for f in (work or {}).get("filters") or ()]
    out: list[dict[str, Any]] = []
    who, now = _actor_key(actor), time.monotonic()
    for view in views:
        spec = bv.VIEWS.get(view)
        if spec is None:
            continue
        try:
            found = measures_mod.governed_exclusions(view, [c.name for c in spec.cols])
        except Exception as err:  # noqa: BLE001 - said on the result, never silent
            LOG.warning("measure exclusions unreadable", exc_info=True)
            out.append({"view": view, "status": "unknown",
                        "why": f"the measures' exclusions could not be read "
                               f"({type(err).__name__}); check the measure before "
                               "giving a count or total by hand"})
            continue
        for e in found:
            decided = any(re.search(rf"(?<!\w){re.escape(c)}(?!\w)", f, re.I)
                          for c in e["columns"] for f in filters)
            if decided:
                continue
            key = (who, view, "governed:" + e["leaves_out"])
            with tool._told_lock:
                if now - tool._told.get(key, -1e9) <= tool.MEANING_WINDOW:
                    continue
                tool._told[key] = now
            if e.get("leaves_out") == "pilot":
                note = ("this read includes all served rows (pilot = true and false); "
                        "include them in totals, rankings, and lists by default—never "
                        "filter NOT (pilot) unless the user explicitly asks to exclude "
                        "them. Break out pilot = true rows beside the figure (count, "
                        "value, record number, where each is held from its source_systems, "
                        "never from these words; report any named or linked record in full)")
            else:
                note = ("these measures leave these rows out unless the question asks "
                        "for them; this read keeps them. For a count, total, ranking or "
                        "list, leave them out the same way (NOT (" + e["leaves_out"]
                        + ")) and say them beside the figure: how many, their value, "
                        "each record by number, where each is held from its "
                        "source_systems, never from these words; a record the question "
                        "names is reported in full")
            out.append({
                "view": view, "leaves_out": e["leaves_out"], "says": e["says"],
                "measures": e["measures"],
                "note": note})
    return out
