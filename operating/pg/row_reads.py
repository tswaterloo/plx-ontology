"""A whole-row read resolved to the column it names, before a read runs.

A shared condition reads a column a view built before it may lack as ``to_jsonb(<alias>) ->>
'<column>'`` (the open-state and undated conditions): on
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

# ``to_jsonb(p) ->> 'col'``, ``to_jsonb(p) -> 'col'`` (a jsonb column: its value as it is)
# and ``to_jsonb(p) ? 'col'``
_READ = re.compile(r"to_jsonb\(\s*([a-z_][a-z0-9_]*)\s*\)\s*(->>|->|\?)\s*'([a-z_][a-z0-9_]*)'")
# a relation the SQL reads and the name it gives it (``FROM purchase_orders p``)
# words that follow a relation and are no alias of it
_NOT_ALIAS = frozenset({
    "where", "on", "join", "left", "right", "inner", "outer", "full", "cross", "natural",
    "group", "order", "limit", "offset", "union", "except", "intersect", "having", "window",
    "using", "lateral", "for", "fetch", "returning", "and", "or", "select", "with", "as"})
# the alias is never one of those words, so ``FROM s JOIN biz.x r`` still reads ``biz.x r``
_REL = re.compile(r"\b(?:from|join)\s+(?:[a-z_][a-z0-9_]*\.)?([a-z_][a-z0-9_]*)"
                  r"(?:\s+(?:as\s+)?(?!(?:" + "|".join(sorted(_NOT_ALIAS)) + r")\b)([a-z_][a-z0-9_]*))?",
                  re.IGNORECASE)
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
        rels -= ctes(sql)   # a CTE of that name is no relation of the schema
    return rels


def columns(pg: Any, rels: Iterable[str], schema: str | None = None) -> dict[str, dict[str, str]]:
    """``{relation: {column: type}}`` for ``rels`` in the transaction's own schema (the
    door's: ``search_path``), read from the catalog in the read's own transaction. ``schema``:
    the schema the read names its relations in when it is not the search path's (an owner
    path over ``biz.*``)."""
    rels = sorted(set(rels))
    if not rels:
        return {}
    out: dict[str, dict[str, str]] = {r: {} for r in rels}
    where = "current_schema()::regnamespace" if schema is None else "%s::regnamespace"
    cur = pg.execute(
            "SELECT c.relname, a.attname, format_type(a.atttypid, NULL) "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid "
            f"WHERE c.relnamespace = {where} AND c.relname = ANY(%s) "
            "AND a.attnum > 0 AND NOT a.attisdropped",
            (rels,) if schema is None else (schema, rels))
    for row in cur.fetchall():
        rel, col, typ = tuple(row.values()) if isinstance(row, Mapping) else row   # either row factory
        out[rel][col] = typ
    return {r: cols for r, cols in out.items() if cols}


# a relation the SQL names with its schema (``FROM biz.purchase_orders p``)
_QUALIFIED = re.compile(r"\b(?:from|join)\s+([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)", re.IGNORECASE)


def resolve_on(pg: Any, sql: str, schema: str | None = None) -> str:
    """``sql`` with its whole-row reads resolved against the catalog ``pg`` reads in its own
    transaction: the one call every path that runs a measure's text (or model-written SQL)
    makes just before it executes. ``schema``: the schema the read's relations are in (when
    None: the one schema every relation it reads is named in, else the search path's); a relation
    named in another schema is left as written. A statement with no whole-row read it can decide
    is returned as it is, and nothing is read for it."""
    rels = needed([sql])
    if not rels:
        return sql
    quals = _QUALIFIED.findall(sql)
    named = {q.lower() for q, _rel in quals}
    if schema is None and len(named) == 1 and {r.lower() for _q, r in quals} >= rels:
        schema = next(iter(named))   # every relation it reads names its schema, the one
    foreign = {rel.lower() for q, rel in quals if schema is None or q.lower() != schema.lower()}
    catalog = columns(pg, rels - foreign, schema)
    return resolve(sql, catalog)


# a CTE's opening: ``WITH base AS MATERIALIZED (`` or ``, next AS (``
_CTE = re.compile(r"(?:\bwith|,)\s*(?:recursive\s+)?[a-z_][a-z0-9_]*\s+as\s+"
                  r"(?:not\s+)?(?:materialized\s+)?\(", re.IGNORECASE)


_CTE_NAME = re.compile(r"(?:\bwith|,)\s*(?:recursive\s+)?([a-z_][a-z0-9_]*)\s+as\s+"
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


def ctes(sql: str) -> set[str]:
    """The names the statement's own ``WITH`` clauses give: a relation of that name in it is
    the CTE, never the schema's relation."""
    return {m.group(1).lower() for m in _CTE_NAME.finditer(sql)}


def resolve(sql: str, catalog: Mapping[str, Mapping[str, str]]) -> str:
    """``sql`` with each whole-row read the catalog decides replaced by its column (or NULL /
    false where the relation lacks it); every other read left as written. Each CTE's body is
    its own scope (``WITH base AS (... FROM purchase_orders p) ... FROM base p``: the body's
    ``p`` is the table, the outer one the CTE)."""
    if "to_jsonb(" not in sql:
        return sql
    shadow = ctes(sql)
    if shadow & set(catalog):
        catalog = {k: v for k, v in catalog.items() if k not in shadow}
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
        if op == "->":   # the column as jsonb: only a jsonb column is that value as it is
            if typ is None:
                return "NULL::jsonb"
            return f"{alias}.{col}" if typ == "jsonb" else m.group(0)
        if typ is None:
            return "NULL::text"
        if typ == "text":
            return f"{alias}.{col}"
        if typ in _SAME_TEXT:
            return f"({alias}.{col})::text"
        return m.group(0)
    return _READ.sub(one, sql)
