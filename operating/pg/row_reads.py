"""A whole-row read resolved to the column it names, before a read runs.

A shared condition reads a column a view built before it may lack as ``to_jsonb(<alias>) ->>
'<column>'`` (``measures.record_class_sql``, the open-state and undated conditions): on
either layout of the table the text runs, and a missing column reads NULL. Over a guarded
view that whole-row read serialises every column of every row, masks included, before the
condition can filter, so the planner can use nothing: the late-PO list took 32 s through the
door against 14 ms as the owner (12-06).

``resolve`` rewrites each such read, once per read and against the catalog the read itself
runs on (``columns``: the relations it names, in the transaction's own schema), into the plain
column (``p.record_class``) when the relation has it, and into NULL (``?``: false) when it
lacks it: the same value on both layouts, decided by the catalog, never per row. A read whose
alias names more than one relation, or a column of a type whose text differs between a cast
and ``->>`` (timestamps, arrays, json), is left as written."""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

# ``to_jsonb(p) ->> 'col'`` and ``to_jsonb(p) ? 'col'``
_READ = re.compile(r"to_jsonb\(\s*([a-z_][a-z0-9_]*)\s*\)\s*(->>|\?)\s*'([a-z_][a-z0-9_]*)'")
# a relation the SQL reads and the name it gives it (``FROM purchase_orders p``)
_REL = re.compile(r"\b(?:from|join)\s+(?:[a-z_][a-z0-9_]*\.)?([a-z_][a-z0-9_]*)"
                  r"(?:\s+(?:as\s+)?([a-z_][a-z0-9_]*))?", re.IGNORECASE)
# words that follow a relation and are no alias of it
_NOT_ALIAS = frozenset({
    "where", "on", "join", "left", "right", "inner", "outer", "full", "cross", "natural",
    "group", "order", "limit", "offset", "union", "except", "intersect", "having", "window",
    "using", "lateral", "for", "fetch", "returning", "and", "or", "select", "with", "as"})
# types whose ``::text`` is the text ``->>`` gives (``text``: read as it is, no cast)
_SAME_TEXT = frozenset({"text", "character varying", "character", "boolean", "smallint",
                        "integer", "bigint", "numeric", "date"})


def relations(sql: str) -> dict[str, set[str]]:
    """Each name a whole-row read could use (a relation's alias, or its own name) and the
    relations it names in ``sql``."""
    out: dict[str, set[str]] = {}
    for rel, alias in _REL.findall(sql):
        rel = rel.lower()
        out.setdefault(rel, set()).add(rel)
        if alias and alias.lower() not in _NOT_ALIAS:
            out.setdefault(alias.lower(), set()).add(rel)
    return out


def needed(sqls: Iterable[str]) -> set[str]:
    """The relations whose columns ``resolve`` needs for these reads (none without a
    whole-row read)."""
    rels: set[str] = set()
    for sql in sqls:
        if "to_jsonb(" not in sql:
            continue
        names = relations(sql)
        for alias, _op, _col in _READ.findall(sql):
            rels |= names.get(alias, set())
    return rels


def columns(pg: Any, rels: Iterable[str]) -> dict[str, dict[str, str]]:
    """``{relation: {column: type}}`` for ``rels`` in the transaction's own schema (the
    door's: ``search_path``), read from the catalog in the read's own transaction."""
    rels = sorted(set(rels))
    if not rels:
        return {}
    out: dict[str, dict[str, str]] = {r: {} for r in rels}
    for rel, col, typ in pg.execute(
            "SELECT c.relname, a.attname, format_type(a.atttypid, NULL) "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
            "WHERE c.relnamespace = current_schema()::regnamespace AND c.relname = ANY(%s) "
            "AND a.attnum > 0 AND NOT a.attisdropped", (rels,)):
        out[rel][col] = typ
    return {r: cols for r, cols in out.items() if cols}


# a CTE's opening: ``WITH base AS MATERIALIZED (`` or ``, next AS (``
_CTE = re.compile(r"(?:\bwith|,)\s*(?:recursive\s+)?[a-z_][a-z0-9_]*\s+as\s+"
                  r"(?:not\s+)?(?:materialized\s+)?\(", re.IGNORECASE)


def _close(sql: str, start: int) -> int:
    """The index of the parenthesis closing the one opened just before ``start`` (quoted
    text skipped); -1 when it never closes."""
    depth, i, quoted, n = 1, start, False, len(sql)
    while i < n:
        ch = sql[i]
        if quoted:
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    i += 2   # a doubled quote inside the text
                    continue
                quoted = False
        elif ch == "'":
            quoted = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def resolve(sql: str, catalog: Mapping[str, Mapping[str, str]]) -> str:
    """``sql`` with each whole-row read the catalog decides replaced by its column (or NULL /
    false where the relation lacks it); every other read left as written. Each CTE's body is
    its own scope (``WITH base AS (... FROM purchase_orders p) ... FROM base p``: the body's
    ``p`` is the table, the outer one the CTE)."""
    if "to_jsonb(" not in sql:
        return sql
    out, rest, pos = [], [], 0
    for m in _CTE.finditer(sql):
        if m.start() < pos:
            continue   # a CTE inside a body already taken: resolved with it
        end = _close(sql, m.end())
        if end < 0:
            return _resolve_flat(sql, catalog)
        rest.append(sql[pos:m.end()])
        out.append((len(rest), resolve(sql[m.end():end], catalog)))
        rest.append("")   # the body's place
        pos = end
    if not out:
        return _resolve_flat(sql, catalog)
    rest.append(sql[pos:])
    marks = [f"\x00{i}\x00" for i in range(len(out))]
    for (slot, _body), mark in zip(out, marks):
        rest[slot] = mark
    outer = _resolve_flat("".join(rest), catalog)
    for (_slot, body), mark in zip(out, marks):
        outer = outer.replace(mark, body, 1)
    return outer


def _resolve_flat(sql: str, catalog: Mapping[str, Mapping[str, str]]) -> str:
    """``resolve`` over one scope: every relation ``sql`` names is in it."""
    if "to_jsonb(" not in sql:
        return sql
    names = relations(sql)

    def one(m: "re.Match[str]") -> str:
        alias, op, col = m.group(1), m.group(2), m.group(3)
        rels = names.get(alias, set())
        if len(rels) != 1:
            return m.group(0)
        cols = catalog.get(next(iter(rels)))
        if not cols:
            return m.group(0)   # the catalog was not read for it: as written
        typ = cols.get(col)
        if op == "?":
            return "true" if typ is not None else "false"
        if typ is None:
            return "NULL::text"
        if typ == "text":
            return f"{alias}.{col}"
        if typ in _SAME_TEXT:
            return f"({alias}.{col})::text"
        return m.group(0)
    return _READ.sub(one, sql)
