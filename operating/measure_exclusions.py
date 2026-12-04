"""A measure read's stated exclusions (Ask plan S2; split from ``ontology_tools_sql``): for
each parameter the read leaves switched off, the rows it leaves out are read by the
measure's statement over exactly those rows (``measures.excluded_statements``: same door,
period and filter, ungrouped) and said beside the figure: how many records (n), the
measure's value over them and their own result id."""
from __future__ import annotations

from typing import Any

from operating import read_ceiling
from operating.ontology_tools_sql_check import check


def excluded(tool: Any, args: dict[str, Any], actor: Any, conn: Any, scope: Any,
             guarded: str, moment: Any) -> list[dict[str, Any]]:
    """S2: per parameter the read left switched off: {parameter, says, n, value, result,
    records (the statement listing them; none when n is 0), say}."""
    from operating import measures
    out: list[dict[str, Any]] = []
    if not isinstance(args.get("measure"), str):
        return out
    for p, made in measures.excluded_statements(
            args["measure"], args.get("days"), args.get("period"), args.get("filter"),
            args.get("parameters")):
        sql = check(made, schemas=tool._schema_names(conn),
                    allowed_schema="" if moment is not None else guarded)
        if moment is not None:
            sql = read_ceiling.bounded_sql(sql, moment, guarded)
        got = tool._query(conn, scope, sql, actor)
        cols = got.get("columns") or []
        rows = [r["cells"] for r in got.get("rows") or () if isinstance(r, dict)]
        entry = {**measures.excluded_of(p, cols, rows), "result": got.get("result")}
        if entry.get("n") != 0:
            # the records themselves, one statement away (h19 12-03: "2 pilot POs left out"
            # was said without naming the two oldest late POs)
            entry["records"] = measures.excluded_records(
                args["measure"], p["id"], args.get("days"), args.get("period"),
                args.get("filter"), args.get("parameters"))
            pid = str(p.get("id") or "")
            n_val = entry.get("n")
            n_txt = f"{n_val}" if isinstance(n_val, int) else "some"
            if pid == "bc_pilot":
                entry["say"] = (
                    f"bc_pilot excluded {n_txt} row(s) — pass parameters={{'bc_pilot': true}} to "
                    "include all served ERP rows in rankings/totals. Beside the figure: state how "
                    "many and their value; where the answer lists records, name each too "
                    "(records is the statement that lists them). Where each is held is its "
                    "source_systems, never these words"
                )
            elif pid == "not_live":
                entry["say"] = (
                    f"not_live excluded {n_txt} open-status row(s) — pass "
                    "parameters={'not_live': true} for all status='open' rows (show both live "
                    "and total open). Beside the figure: state how many and their value; where "
                    "the answer lists records, name each too (records is the statement that lists "
                    "them). Where each is held is its source_systems, never these words"
                )
            else:
                entry["say"] = ("beside the figure: how many and their value; where the answer "
                                "lists records, each of these by number too (records is the "
                                "statement that lists them). Where each is held is its "
                                "source_systems, never these words")
        out.append(entry)
    return out


def exclusion_note(entries: list[dict[str, Any]], *, grouped: bool = False) -> str | None:
    """Crisp top-level note when ``bc_pilot`` or ``not_live`` excludes >0 rows from a
    measure result (especially grouped ``by=...`` rankings)."""
    bits: list[str] = []
    scope_txt = " from this grouped ranking" if grouped else ""
    for e in entries:
        pid = str(e.get("parameter") or "")
        n = e.get("n")
        if not isinstance(n, int) or n <= 0:
            continue
        if pid == "bc_pilot":
            bits.append(
                f"bc_pilot excluded {n} row(s){scope_txt} (pass parameters={{'bc_pilot': true}} "
                "to include all served ERP rows)"
            )
        elif pid == "not_live":
            bits.append(
                f"not_live excluded {n} open-status row(s){scope_txt} (pass "
                "parameters={'not_live': true} for all status='open' rows)"
            )
    return "; ".join(bits) if bits else None
