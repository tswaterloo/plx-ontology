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
            entry["say"] = ("beside the figure: how many and their value; where the answer "
                            "lists records, each of these by number too (records is the "
                            "statement that lists them). Where each is held is its "
                            "source_systems, never these words")
        out.append(entry)
    return out
