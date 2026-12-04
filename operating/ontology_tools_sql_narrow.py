"""plx.sql's index narrowing of a checked statement over the communications views (12-02, Ask
speed; the functions: ``operating.pg.sql_narrow``).

A guarded view is a ``security_barrier`` view: a predicate of the model's that is not
leakproof (``said ILIKE '%stork%'``, ``sender ~* 'intuit'``, ``domains && ARRAY[...]``) is
checked only above it, on every row the reader may read in the window (12-02: one statement
walked the reader's mail since 2025-06 for 225 s with a trigram index on ``subject`` unused).
``rewrite`` adds, beside each top-level WHERE condition of a SELECT over ``emails``,
``teams_messages`` or ``attachments`` that an index can answer, the condition
``<alias>.handle = ANY(narrow(...))``: the handles the guarded view shows where that same
predicate holds, found by the table's index (``narrow`` re-checks each on the view's own
column). The model's own condition stays as written, so the rows are exactly those of the
statement as written; only how they are found changes. The text sent is the model's
statement for every other purpose (the scope line, the result's kept SQL).

A condition is narrowed when it is, after its parentheses: ``col LIKE|ILIKE|~|~* '<text>'``,
``col LIKE|ILIKE|~|~* ANY(ARRAY['<text>', ...])``, ``col &&|@> ARRAY['<text>', ...]`` on a
column with the index that serves it (``indexed``: read from the catalog, never assumed);
an OR of such conditions (all of them, else not narrowed); an AND holding one (its first).
Anything else (NOT, a column compared with a column, a cast, a CTE named like a view, an
unqualified column where the FROM has several items, a column alias list) is left alone:
the statement runs as written. A replay of a past moment is never narrowed. Neither is an
item with an array condition the view itself reads by the column's index (migration 0051's
LEAKPROOF text[] ``&&`` / ``@>``: ``Indexed.pushed``): the planner reads it by that index.

``mentions('<view>', '<words>')`` (the model's whole-text match, ``sql_narrow``): the words
are made the word index's query (``comms_search.tsquery``, the one tokenizer of plx.search)
before the statement is sent; anything but two string literals is refused."""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

from operating.ontology_tools_identity import ToolError

# each view with its date column (``sql_narrow.VIEWS``: one map)
from operating.pg.sql_narrow import VIEWS as DATES  # noqa: E402
VIEWS = tuple(DATES)
_TEXT_OPS = {"like": "~~", "ilike": "~~*", "~~": "~~", "~~*": "~~*", "~": "~", "~*": "~*"}
_ARRAY_OPS = ("&&", "@>")
# a clause keyword that ends a FROM list or a WHERE condition at its own depth
_ENDS = frozenset("""where group order limit having window union intersect except offset
fetch for returning""".split())
_JOINS = frozenset("join inner left right full outer cross natural lateral".split())
CACHE_SECONDS = 300.0
# where a lookup's ``within`` goes (the handles of the conditions read before it; NUL never
# occurs in a checked statement, so a literal of the model's cannot hold it)
WITHIN = "\x00within\x00"
_log = logging.getLogger(__name__)


# ------------------------------------------------------------------------------ tokens

@dataclass(frozen=True)
class Tok:
    kind: str     # word, qident, string, number, op, punct
    text: str     # as written
    start: int
    end: int

    @property
    def low(self) -> str:
        return self.text.lower() if self.kind == "word" else self.text


_OP_CHARS = set("+-*/<>=~!@#%^&|`?")


def tokens(sql: str) -> list[Tok]:
    """The statement's tokens with their places (whitespace dropped). The checker has
    already refused comments, dollar and escape strings."""
    out, i, n = [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
        elif ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append(Tok("string", sql[i:j + 1], i, j + 1))
            i = j + 1
        elif ch == '"':
            j = sql.find('"', i + 1)
            while j != -1 and j + 1 < n and sql[j + 1] == '"':
                j = sql.find('"', j + 2)
            j = n - 1 if j == -1 else j
            out.append(Tok("qident", sql[i:j + 1], i, j + 1))
            i = j + 1
        elif ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in "_$"):
                j += 1
            out.append(Tok("word", sql[i:j], i, j))
            i = j
        elif ch.isdigit():
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "."):
                j += 1
            out.append(Tok("number", sql[i:j], i, j))
            i = j
        elif ch == ":" and sql[i:i + 2] == "::":
            out.append(Tok("op", "::", i, i + 2))
            i += 2
        elif ch in _OP_CHARS:
            j = i + 1
            while j < n and sql[j] in _OP_CHARS:
                j += 1
            out.append(Tok("op", sql[i:j], i, j))
            i = j
        else:
            out.append(Tok("punct", ch, i, i + 1))
            i += 1
    return out


def _close(toks: list[Tok], i: int, opening: str = "(", closing: str = ")") -> int:
    """The index of the token closing the bracket opened at ``i``."""
    depth = 0
    for j in range(i, len(toks)):
        if toks[j].kind == "punct" and toks[j].text == opening:
            depth += 1
        elif toks[j].kind == "punct" and toks[j].text == closing:
            depth -= 1
            if depth == 0:
                return j
    return len(toks) - 1


# ------------------------------------------------------------------------------ indexes

@dataclass(frozen=True)
class Indexed:
    """What the live tables' indexes serve (``sql_narrow``'s functions present)."""
    text: frozenset[tuple[str, str]]    # (view, column) with a trigram index
    array: frozenset[tuple[str, str]]   # (view, column) with a GIN array index
    narrow: bool
    mentions: bool
    # the text[] ``&&`` / ``@>`` of migration 0051 are there (``plx_ops``, LEAKPROOF, in the
    # GIN array family): a view's own array condition then reads the column's index below
    # the guard (``pushed``), with no lookup of ours
    pushed: bool = False


_CACHE: dict[str, tuple[float, Indexed]] = {}
_CACHE_LOCK = threading.Lock()


def indexed(pg: Any, biz: str, guarded: str) -> Indexed:
    """The catalog's answer (cached ``CACHE_SECONDS`` per schema): the trigram and GIN array
    indexes of the communications tables and whether the functions exist."""
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(guarded)
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    rows = pg.execute(
        "SELECT c.relname, a.attname, opc.opcname FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_am am ON am.oid = ic.relam "
        "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = i.indkey[0] "
        "JOIN pg_opclass opc ON opc.oid = i.indclass[0] "
        "WHERE n.nspname = %s AND c.relname = ANY(%s) AND am.amname = 'gin' "
        "AND i.indnatts = 1 AND i.indisvalid AND i.indexprs IS NULL AND i.indpred IS NULL",
        (biz, list(VIEWS))).fetchall()
    text = frozenset((t, c) for t, c, opc in rows if opc == "gin_trgm_ops")
    array = frozenset((t, c) for t, c, opc in rows if opc == "array_ops")
    have = pg.execute(
        "SELECT to_regprocedure(%s) IS NOT NULL AND to_regprocedure(%s) IS NOT NULL, "
        "to_regprocedure(%s) IS NOT NULL",
        (f"{guarded}.narrow(text, text, text, text, timestamptz, timestamptz, text[])",
         f"{guarded}.narrow(text, text, text, text[], timestamptz, timestamptz, text[])",
         f"{guarded}.mentions(text, tsquery)")).fetchone()
    # both operators LEAKPROOF and members of the GIN array family (``plx_ops``: first on the
    # door's search path after the views, so a reader's text[] && / @> resolves to them)
    (pushed,) = pg.execute(
        "SELECT count(*) = 2 FROM pg_catalog.pg_amop ao "
        "JOIN pg_catalog.pg_operator o ON o.oid = ao.amopopr "
        "JOIN pg_catalog.pg_proc p ON p.oid = o.oprcode "
        "JOIN pg_catalog.pg_opfamily f ON f.oid = ao.amopfamily "
        "JOIN pg_catalog.pg_am am ON am.oid = ao.amopmethod "
        "WHERE o.oprnamespace = to_regnamespace('plx_ops') AND o.oprname IN ('&&', '@>') "
        "AND o.oprleft = 'text[]'::regtype AND o.oprright = 'text[]'::regtype "
        "AND p.proleakproof AND f.opfname = 'array_ops' AND am.amname = 'gin'").fetchone()
    got = Indexed(text, array, bool(have[0]), bool(have[1]), bool(pushed))
    with _CACHE_LOCK:
        _CACHE[guarded] = (now, got)
    return got


def forget() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


# ------------------------------------------------------------------------------ rewrite

@dataclass
class _Item:
    view: Optional[str]   # a communications view, else None (a table, subquery, function)
    name: str             # the name it is exposed by (its alias, else its own name)
    renamed: bool         # a column alias list: its columns are not the view's


def _from_items(toks: list[Tok], lo: int, hi: int, guarded: str, ctes: set[str]
                ) -> list[_Item]:
    """The items of the FROM list between ``lo`` and ``hi`` (tokens at its own depth)."""
    items, i = [], lo
    while i < hi:
        t = toks[i]
        if t.kind == "punct" and t.text == ",":
            i += 1
            continue
        if t.kind == "word" and t.low in _JOINS:
            i += 1
            continue
        if t.kind == "word" and t.low in ("on", "using"):
            # the join condition: skip to the next item at this depth
            j = i + 1
            while j < hi:
                u = toks[j]
                if u.kind == "punct" and u.text == "(":
                    j = _close(toks, j) + 1
                    continue
                if (u.kind == "punct" and u.text == ",") or (u.kind == "word" and u.low in _JOINS):
                    break
                j += 1
            i = j
            continue
        view, name, j = None, "", i
        if t.kind == "punct" and t.text == "(":
            j = _close(toks, i) + 1
        elif t.kind in ("word", "qident"):
            words = [t]
            j = i + 1
            while j + 1 < hi and toks[j].kind == "punct" and toks[j].text == "." \
                    and toks[j + 1].kind in ("word", "qident"):
                words.append(toks[j + 1])
                j += 2
            if j < hi and toks[j].kind == "punct" and toks[j].text == "(":
                j = _close(toks, j) + 1        # a function in FROM
            else:
                names = [w.text.lower() if w.kind == "word" else w.text[1:-1] for w in words]
                bare = names[-1]
                qualified_ok = len(names) == 1 or (len(names) == 2 and names[0] == guarded)
                if bare in VIEWS and qualified_ok and not (len(names) == 1 and bare in ctes):
                    view = bare
                name = bare
        else:
            i += 1
            continue
        renamed = False
        if j < hi and toks[j].kind == "word" and toks[j].low == "as":
            j += 1
        if j < hi and toks[j].kind in ("word", "qident") and toks[j].low not in _ENDS \
                and toks[j].low not in _JOINS and toks[j].low not in ("on", "using"):
            name = toks[j].text.lower() if toks[j].kind == "word" else toks[j].text[1:-1]
            j += 1
            if j < hi and toks[j].kind == "punct" and toks[j].text == "(":
                renamed = True
                j = _close(toks, j) + 1
        items.append(_Item(view, name, renamed))
        i = j
    return items


def _split(toks: list[Tok], lo: int, hi: int, word: str) -> list[tuple[int, int]]:
    """``[lo, hi)`` split at ``word`` (AND / OR) at depth 0, an AND of BETWEEN kept."""
    parts, depth, start, between = [], 0, lo, False
    for k in range(lo, hi):
        t = toks[k]
        if (t.kind == "punct" and t.text in "([") or (t.kind == "word" and t.low == "case"):
            depth += 1   # a CASE's AND / OR is inside it, never a condition of the WHERE
        elif (t.kind == "punct" and t.text in ")]") or (t.kind == "word" and t.low == "end"):
            depth -= 1
        elif depth == 0 and t.kind == "word":
            if t.low == "between":
                between = True
            elif t.low == word:
                if word == "and" and between:
                    between = False
                    continue
                parts.append((start, k))
                start = k + 1
    parts.append((start, hi))
    return parts


def _strings_array(toks: list[Tok], lo: int, hi: int) -> Optional[list[str]]:
    """``ARRAY['a', 'b']`` exactly between ``lo`` and ``hi``: its string literals."""
    if hi - lo < 3 or toks[lo].low != "array" or toks[lo + 1].text != "[" \
            or toks[hi - 1].text != "]" or _close(toks, lo + 1, "[", "]") != hi - 1:
        return None
    inner = toks[lo + 2:hi - 1]
    if not inner or len(inner) % 2 == 0:
        return None
    for n, t in enumerate(inner):
        if (n % 2 == 0 and t.kind != "string") or (n % 2 == 1 and t.text != ","):
            return None
    return [t.text for t in inner[::2]]


class _Scope:
    def __init__(self, sql: str, toks: list[Tok], items: list[_Item], ix: Indexed,
                 guarded: str) -> None:
        self.sql, self.toks, self.items, self.ix, self.g = sql, toks, items, ix, guarded
        self.by_name = {it.name: it for it in items}
        self.window: dict[int, list[str]] = {}   # id(item) -> [since, until] literals

    def bound(self, lo: int, hi: int) -> None:
        """A top-level condition that bounds a view's date column by a literal
        (``received_at >= '2026-07-14'``, ``< ...``, ``BETWEEN 'a' AND 'b'``): kept as that
        item's window. Every row of the scope meets it, so the window narrows exactly."""
        t = self.toks
        for k in range(lo + 1, min(hi, lo + 4)):
            if (t[k].kind == "op" and t[k].text in (">=", ">", "<=", "<")) or t[k].low == "between":
                break
        else:
            return
        ref = self._column(lo, k)
        if ref is None or ref[1] != DATES[ref[0].view]:
            return
        win = self.window.setdefault(id(ref[0]), [None, None])
        rest = t[k + 1:hi]
        if t[k].low == "between":
            if len(rest) == 3 and rest[0].kind == rest[2].kind == "string" and rest[1].low == "and":
                win[0], win[1] = win[0] or rest[0].text, win[1] or rest[2].text
        elif len(rest) == 1 and rest[0].kind == "string":
            side = 0 if t[k].text.startswith(">") else 1
            win[side] = win[side] or rest[0].text

    def _bounds(self, item: _Item) -> str:
        since, until = self.window.get(id(item), [None, None])
        return (f", {since or 'NULL'}::timestamptz, {until or 'NULL'}::timestamptz, {WITHIN}")

    def _column(self, lo: int, hi: int) -> Optional[tuple[_Item, str]]:
        """The (item, column) a ``[alias.]col`` reference names, when it is a view's."""
        t = self.toks
        if hi - lo == 1 and t[lo].kind == "word":
            if len(self.items) != 1:
                return None
            item, col = self.items[0], t[lo].low
        elif hi - lo == 3 and t[lo].kind in ("word", "qident") and t[lo + 1].text == "." \
                and t[lo + 2].kind == "word":
            q = t[lo].low if t[lo].kind == "word" else t[lo].text[1:-1]
            item, col = self.by_name.get(q), t[lo + 2].low
            if item is None:
                return None
        else:
            return None
        if item.view is None or item.renamed:
            return None
        return item, col

    def narrowed(self, lo: int, hi: int) -> Optional[tuple[_Item, Optional[str], bool]]:
        """(item, an expression of the handles holding every row ``[lo, hi)`` admits, whether
        the view reads those rows by an index of its own: ``pushed``, then no expression is
        needed and may be None)."""
        t = self.toks
        while hi - lo >= 2 and t[lo].text == "(" and t[lo].kind == "punct" \
                and _close(t, lo) == hi - 1:
            lo, hi = lo + 1, hi - 1
        ors = _split(t, lo, hi, "or")
        if len(ors) > 1:
            got = [self.narrowed(a, b) for a, b in ors]
            if any(g is None for g in got) or len({id(g[0]) for g in got}) != 1:
                return None
            if all(g[2] for g in got):
                return got[0][0], None, True
            if any(g[1] is None for g in got):
                return None
            return got[0][0], "(" + " || ".join(g[1] for g in got) + ")", False
        ands = _split(t, lo, hi, "and")
        if len(ands) > 1:
            found = [g for g in (self.narrowed(a, b) for a, b in ands) if g is not None]
            # an index read of the view's own bounds the AND; else its first lookup
            return next((g for g in found if g[2]), found[0] if found else None)
        return self._atom(lo, hi)

    def _atom(self, lo: int, hi: int) -> Optional[tuple[_Item, Optional[str], bool]]:
        t = self.toks
        for k in range(lo + 1, min(hi, lo + 4)):
            op = t[k].low if t[k].kind in ("word", "op") else None
            if op in _TEXT_OPS or op in _ARRAY_OPS or op in ("=", "in"):
                break
        else:
            return None
        ref = self._column(lo, k)
        if ref is None:
            return None
        item, col = ref
        rest = (k + 1, hi)
        if op in ("=", "in"):
            # Recognize direct handle predicates (including ``handle = ANY(ARRAY[...]::text[])``
            # produced by ``words_of`` expanding ``mentions(...)``) so OR clauses such as
            # ``name ILIKE '%5482%' OR handle = ANY(mentions('attachments', '5482'))`` can
            # narrow BOTH branches into one indexed ``handle = ANY(...)`` instead of falling
            # back to a full security_barrier table scan (34 s -> ~30 ms).
            if col != "handle":
                return None
            if op == "=":
                if hi - rest[0] == 1 and t[rest[0]].kind == "string":
                    return item, f"ARRAY[{t[rest[0]].text}]::text[]", True
                if hi - rest[0] >= 4 and t[rest[0]].low == "any" and t[rest[0] + 1].text == "(" \
                        and _close(t, rest[0] + 1) == hi - 1:
                    inner_lo, inner_hi = rest[0] + 2, hi - 1
                    # Strip optional trailing ``::text[]`` cast on the array literal
                    if inner_hi - inner_lo >= 4 and t[inner_hi - 4].text == "::" \
                            and t[inner_hi - 3].low == "text" \
                            and t[inner_hi - 2].text == "[" and t[inner_hi - 1].text == "]":
                        inner_hi -= 4
                    arr = _strings_array(t, inner_lo, inner_hi)
                    if arr is not None:
                        return item, f"ARRAY[{', '.join(arr)}]::text[]", True
                    # PG array literal string from ``words_of`` / ``psql.Literal`` (e.g. ``'{h1,h2}'::text[]``)
                    if inner_hi - inner_lo == 1 and t[inner_lo].kind == "string":
                        s_lit = t[inner_lo].text
                        if len(s_lit) >= 4 and s_lit[1] == "{" and s_lit[-2] == "}":
                            return item, f"{s_lit}::text[]", True
                    # Empty literal array: ``ARRAY[]::text[]``
                    if (inner_hi - inner_lo == 3 and t[inner_lo].low == "array"
                            and t[inner_lo + 1].text == "[" and t[inner_lo + 2].text == "]"):
                        return item, "ARRAY[]::text[]", True
                return None
            # handle IN ('h1', 'h2', ...)
            if hi - rest[0] >= 3 and t[rest[0]].text == "(" and _close(t, rest[0]) == hi - 1:
                inner = t[rest[0] + 1:hi - 1]
                if inner and len(inner) % 2 == 1 and all(
                        (n % 2 == 0 and tok.kind == "string") or (n % 2 == 1 and tok.text == ",")
                        for n, tok in enumerate(inner)):
                    return item, f"ARRAY[{', '.join(tok.text for tok in inner[::2])}]::text[]", True
            return None
        call = f"{self.g}.narrow('{item.view}', '{col}', "
        if op in _ARRAY_OPS:
            if (item.view, col) not in self.ix.array:
                return None
            arr = _strings_array(t, *rest)
            if arr is None:
                # a value of another row (a lateral's ``e.customers && c.party_handles``): no
                # lookup can be written for it, and the view reads it by its index all the same
                return (item, None, True) if self.ix.pushed else None
            return (item, f"{call}'{op}', ARRAY[{', '.join(arr)}]::text[]{self._bounds(item)})",
                    self.ix.pushed)
        if (item.view, col) not in self.ix.text:
            return None
        sym = _TEXT_OPS[op]
        if hi - rest[0] == 1 and t[rest[0]].kind == "string":
            return item, f"{call}'{sym}', {t[rest[0]].text}::text{self._bounds(item)})", False
        # col ILIKE ANY (ARRAY['a', 'b'])
        if hi - rest[0] >= 6 and t[rest[0]].low == "any" and t[rest[0] + 1].text == "(" \
                and _close(t, rest[0] + 1) == hi - 1:
            arr = _strings_array(t, rest[0] + 2, hi - 1)
            if arr:
                return item, "(" + " || ".join(f"{call}'{sym}', {s}::text{self._bounds(item)})"
                                               for s in arr) + ")", False
        return None


def _ctes(toks: list[Tok]) -> set[str]:
    """The names a WITH defines (``name AS (``, ``name AS MATERIALIZED (``, ``name(cols) AS``)."""
    out = set()
    for k, t in enumerate(toks):
        if t.kind not in ("word", "qident"):
            continue
        j = k + 1
        if j < len(toks) and toks[j].text == "(" and toks[j].kind == "punct":
            j = _close(toks, j) + 1
        if j < len(toks) and toks[j].low == "as":
            j += 1
            while j < len(toks) and toks[j].low in ("not", "materialized"):
                j += 1
            if j < len(toks) and toks[j].text == "(" and toks[j].kind == "punct":
                out.add(t.text.lower() if t.kind == "word" else t.text[1:-1])
    return out


def rewrite(sql: str, ix: Indexed, guarded: str, value: Any = None) -> str:
    """``sql`` with each narrowable WHERE condition's handle lookup added beside it (module
    docstring); ``sql`` itself when nothing can be narrowed. ``value(expr)``: the text put in
    place of each lookup's expression (``prepare``: its result, read once, as a constant)."""
    if not ix.narrow or not re.search(r"\b(" + "|".join(VIEWS) + r")\b", sql, re.I):
        return sql
    toks = tokens(sql)
    ctes = _ctes(toks)
    inserts: list[tuple[int, str]] = []
    # each SELECT's FROM: depth by depth (a FROM inside a call, extract/substring, has no
    # SELECT at its own depth)
    depth, selects, stack = 0, {0: False}, []
    for k, t in enumerate(toks):
        if t.kind == "punct" and t.text == "(":
            depth += 1
            selects[depth] = False
            stack.append(k)
            continue
        if t.kind == "punct" and t.text == ")":
            selects.pop(depth, None)
            depth -= 1
            if stack:
                stack.pop()
            continue
        if t.kind != "word":
            continue
        if t.low == "select":
            selects[depth] = True
        elif t.low == "from" and selects.get(depth):
            end = _clause_end(toks, k + 1, frozenset(_ENDS))
            items = _from_items(toks, k + 1, end, guarded, ctes)
            if not any(it.view for it in items):
                continue
            if end < len(toks) and toks[end].kind == "word" and toks[end].low == "where":
                w_end = _clause_end(toks, end + 1, frozenset(_ENDS - {"where"}))
                scope = _Scope(sql, toks, items, ix, guarded)
                adds = []
                # AND binds before OR: a WHERE that is an OR at its top is one condition
                ors = _split(toks, end + 1, w_end, "or")
                conds = [(end + 1, w_end)] if len(ors) > 1 else \
                    _split(toks, end + 1, w_end, "and")
                if len(ors) == 1:
                    for a, b in conds:
                        scope.bound(a, b)
                # per item, its conditions in the order written; read (``value``) each one
                # among the handles of those before it, so a wide one after a narrow one
                # reads only the narrow one's rows; the last read is every condition's
                per_item: dict[int, tuple[_Item, list[str]]] = {}
                pushed: set[int] = set()
                for a, b in conds:
                    got = scope.narrowed(a, b)
                    if got is not None:
                        exprs = per_item.setdefault(id(got[0]), (got[0], []))[1]
                        if got[2]:
                            pushed.add(id(got[0]))
                        else:
                            exprs.append(got[1])
                # an item a condition of its own reads by its index below the guard
                # (``Indexed.pushed``: a text[] && / @>) gets no lookup: the planner reads it
                # by that index and checks the rest on those rows. Its lookups would read the
                # same rows twice more (the table's candidates, then each through the guarded
                # view): 12-03 replay, 1.6-4.8 s of lookups for statements whose own read took
                # 0.1-0.25 s (a mailbox's 143k mails as one lookup's candidates)
                for key in pushed:
                    per_item.pop(key, None)
                for item, exprs in per_item.values():
                    if value is None:
                        adds += [f"{item.name}.handle = ANY({e.replace(WITHIN, 'NULL')})"
                                 for e in exprs]
                        continue
                    within = "NULL"
                    for e in exprs:
                        within = value(e.replace(WITHIN, within))
                    adds.append(f"{item.name}.handle = ANY({within})")
                if adds:
                    first = toks[end + 1].start
                    last = toks[w_end - 1].end
                    inserts.append((first, "("))
                    inserts.append((last, ") AND " + " AND ".join(adds)))
    if not inserts:
        return sql
    out = sql
    for at, text in sorted(inserts, key=lambda x: x[0], reverse=True):
        out = out[:at] + text + out[at:]
    return out


def _clause_end(toks: list[Tok], lo: int, ends: frozenset[str]) -> int:
    """The token index where the clause starting at ``lo`` ends at its own depth."""
    depth = 0
    for k in range(lo, len(toks)):
        t = toks[k]
        if t.kind == "punct" and t.text in "([":
            depth += 1
        elif t.kind == "punct" and t.text in ")]":
            if depth == 0:
                return k
            depth -= 1
        elif depth == 0 and t.kind == "word" and t.low in ends:
            return k
        elif depth == 0 and t.kind == "punct" and t.text == ";":
            return k
    return len(toks)


# ------------------------------------------------------------------------------ mentions

_MENTIONS = re.compile(r"\bmentions\s*\(", re.I)


def calls_mentions(sql: str) -> bool:
    """Whether the statement calls ``mentions`` (a word token followed by "(")."""
    if not _MENTIONS.search(sql):
        return False
    toks = tokens(sql)
    return any(t.kind == "word" and t.low == "mentions" and k + 1 < len(toks)
               and toks[k + 1].text == "(" for k, t in enumerate(toks))


def words_of(sql: str, ix: Indexed, guarded: str = "", value: Any = None) -> str:
    """``sql`` with each ``mentions('<view>', '<words>')``'s words made the word index's
    query; ``invalid_sql`` for any other form, an unknown view, or words with nothing to
    search for (fail closed: never a call whose words would be read another way)."""
    if not _MENTIONS.search(sql):
        return sql
    toks = tokens(sql)
    edits: list[tuple[int, int, str]] = []
    for k, t in enumerate(toks):
        if t.kind != "word" or t.low != "mentions" or k + 1 >= len(toks) \
                or toks[k + 1].text != "(":
            continue
        end = _close(toks, k + 1)
        args = toks[k + 2:end]
        if len(args) != 3 or args[0].kind != "string" or args[1].text != "," \
                or args[2].kind != "string":
            raise ToolError("invalid_sql", "mentions takes two text literals: "
                            "mentions('emails' | 'teams_messages' | 'attachments', '<words>')",
                            "write the words in the call itself")
        view = args[0].text[1:-1].replace("''", "'")
        if view not in VIEWS:
            raise ToolError("invalid_sql", f"mentions reads emails, teams_messages or "
                            f"attachments, not {view!r}")
        if not ix.mentions:
            raise ToolError("not_ready", "the whole-text match is not installed on this store "
                            "yet", "use plx.search for words in mail and Teams text")
        from operating.pg import comms_search
        try:
            q = comms_search.tsquery(args[2].text[1:-1].replace("''", "'"))
        except comms_search.SearchInputError as exc:
            raise ToolError("invalid_sql", f"mentions: {exc}") from None
        words = "'" + q.replace("'", "''") + "'::tsquery"
        if value is None:
            edits.append((args[2].start, args[2].end, words))
        else:   # the whole call (with a schema it names) in place of its result
            start = toks[k - 2].start if k >= 2 and toks[k - 1].text == "." else t.start
            edits.append((start, toks[end].end,
                          value(f"{guarded}.mentions({args[0].text}, {words})")))
    out = sql
    for a, b, text in sorted(edits, reverse=True):
        out = out[:a] + text + out[b:]
    return out


def prepare(sql: str, pg: Any, biz: str, guarded: str) -> str:
    """The statement as sent: each ``mentions`` call and each narrowing lookup read ONCE in
    the reader's own transaction (its role and settings: only handles its guarded view
    shows) and put in as a constant array. A function call left in the statement can be
    planned as a filter and run once per row (12-02: a 0.2 s Teams read took 108 s); a
    constant is an index condition or a hashed filter, and the text differs per reader, so
    no plan is shared. A catalog that cannot be read leaves the statement as written
    (logged: the rows are the same, only slower; mentions is then refused)."""
    try:
        with pg.transaction():   # a savepoint: a failed read leaves the reader's transaction usable
            ix = indexed(pg, biz, guarded)
    except Exception:  # noqa: BLE001 - not narrowed, said in the log; mentions then refused
        _log.warning("plx.sql narrowing: the catalog could not be read", exc_info=True)
        ix = Indexed(frozenset(), frozenset(), False, False)

    def value(expr: str) -> str:
        from psycopg import sql as psql
        got = pg.execute(f"SELECT {expr}").fetchone()[0] or []
        return psql.Literal([str(h) for h in got]).as_string(pg) + "::text[]"
    return rewrite(words_of(sql, ix, guarded, value), ix, guarded, value)


# ------------------------------------------------------------------------------ join plan guard

_NESTED_SEQ_MIN_COST = 500.0
_DISABLED_PLAN_COST = 1e9


def has_nested_seq_scan(node: Any, *, min_cost: float = _NESTED_SEQ_MIN_COST) -> bool:
    """Whether a PostgreSQL JSON EXPLAIN plan contains a pathological ``Nested Loop``:

    1. Inner child (unwrapping ``Materialize`` / ``Subquery Scan`` / ``Result`` / ``Memoize``)
       is an unindexed ``Seq Scan`` costing at least ``min_cost``; OR
    2. A cartesian ``Nested Loop`` with a ``Join Filter`` (non-indexed join, never a
       parameterized Index Scan) where either side is a costly ``Seq Scan`` (``>= min_cost``)
       or the inner side is ``Materialize``.

    Because guarded ``security_barrier`` views filter on ``access_class <@ <InitPlan>``,
    PostgreSQL's planner uses a ~1% default selectivity and can estimate ``rows=6`` on
    ``sales_orders WHERE status = 'open'`` (actually 759 rows) and ``rows=1726`` on
    ``sales_order_lines`` (actually 219k rows), picking a cartesian Nested Loop
    (166.5M comparisons, 15-28 s timeout) instead of a ~0.3 s Hash Join."""
    if not isinstance(node, dict):
        return False
    plans = node.get("Plans") or []
    if node.get("Node Type") == "Nested Loop" and len(plans) >= 2:
        def _has_seq(sub: Any) -> bool:
            if not isinstance(sub, dict):
                return False
            nt = sub.get("Node Type")
            if nt in ("Seq Scan", "Parallel Seq Scan") and float(sub.get("Total Cost") or 0.0) >= min_cost:
                return True
            if nt in ("Materialize", "Subquery Scan", "Result", "Memoize",
                      "Gather", "Gather Merge", "Sort", "Hash"):
                return any(_has_seq(c) for c in (sub.get("Plans") or ()))
            return False

        def _is_materialized(sub: Any) -> bool:
            return (isinstance(sub, dict)
                    and sub.get("Node Type") == "Materialize"
                    and float(sub.get("Total Cost") or 0.0) >= min_cost)

        if _has_seq(plans[1]):
            return True
        if node.get("Join Filter") and (_has_seq(plans[0]) or _is_materialized(plans[1])):
            return True
    return any(has_nested_seq_scan(c, min_cost=min_cost) for c in plans)


def avoid_nested_seq_scan(pg: Any, run_sql: str, plan: list[Any], *,
                          min_cost: float = _NESTED_SEQ_MIN_COST) -> list[Any]:
    """If ``plan`` has a pathological ``Nested Loop`` over a costly inner ``Seq Scan``,
    re-plan inside this read-only transaction with ``SET LOCAL enable_nestloop = off``.
    Keep the non-nested-loop plan (e.g. Hash Join / Merge Join) only when it eliminates
    the nested Seq Scan without hitting PostgreSQL's disabled-node penalty (``>= 1e9``,
    e.g. non-equijoin or ``LATERAL``); otherwise immediately restore ``enable_nestloop = on``."""
    import json
    root = plan[0].get("Plan") if isinstance(plan, list) and plan and isinstance(plan[0], dict) else None
    if not has_nested_seq_scan(root, min_cost=min_cost):
        return plan
    pg.execute("SET LOCAL enable_nestloop = off")
    (alt_raw,) = pg.execute("EXPLAIN (FORMAT JSON) SELECT * FROM (\n" + run_sql + "\n) AS plx_q").fetchone()
    alt = alt_raw if isinstance(alt_raw, list) else json.loads(alt_raw)
    alt_root = alt[0].get("Plan") if isinstance(alt, list) and alt and isinstance(alt[0], dict) else None
    alt_cost = float((alt_root or {}).get("Total Cost") or _DISABLED_PLAN_COST)
    if alt_root is not None and not has_nested_seq_scan(alt_root, min_cost=min_cost) and alt_cost < _DISABLED_PLAN_COST:
        return alt
    pg.execute("SET LOCAL enable_nestloop = on")
    return plan
