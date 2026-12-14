"""plx.sql's check of a statement before it is sent (split from ``ontology_tools_sql``,
whose docstring states the rules; fail closed): one SELECT or WITH, no statement
keyword, dollar or escape string, parameter or locking clause (SQL comments are stripped
outside literals before checking), only the views' schema, and every function called one
of ``FUNCTIONS``. ``ontology_tools_sql`` re-exports every name, so callers and tests keep
reading them there."""
from __future__ import annotations

import re
from typing import Any, Iterable

from operating.ontology_tools_identity import ToolError
from operating.pg import business_views as bv


# to_jsonb (11-23): a measure's row definition names a column a view may not have yet
# (``to_jsonb(sales_orders) ->> 'open_state'`` reads NULL on a table built before it, where a
# bare name is an error); the row it makes is the GUARDED view's own, so a masked cell is NULL
FUNCTIONS = frozenset("""
count sum avg min max stddev stddev_samp stddev_pop variance var_samp var_pop
percentile_cont percentile_disc mode string_agg array_agg bool_and bool_or every any_value
bit_and bit_or bit_xor range_agg
round trunc ceil ceiling floor abs sign mod power sqrt cbrt exp ln log div width_bucket
degrees radians pi scale min_scale trim_scale gcd lcm
greatest least coalesce nullif date_trunc date_part date_bin extract age
make_date make_time make_timestamp make_timestamptz make_interval timezone
justify_days justify_interval isfinite to_char to_date to_number to_timestamp now
lower upper initcap length char_length octet_length bit_length
trim btrim ltrim rtrim lpad rpad substring substr left right overlay
position strpos replace split_part concat concat_ws reverse format translate md5
ascii chr quote_ident quote_literal normalize
regexp_replace regexp_match regexp_matches regexp_count regexp_substr
regexp_split_to_array regexp_split_to_table starts_with
cardinality array_length array_position array_positions array_remove array_replace
array_to_string string_to_array array_cat array_append array_prepend
array_dims array_lower array_upper array_ndims trim_array
num_nulls num_nonnulls
unnest generate_series row_number rank dense_rank percent_rank cume_dist ntile lag lead
first_value last_value nth_value to_tsvector to_tsquery plainto_tsquery phraseto_tsquery
websearch_to_tsquery ts_rank ts_rank_cd ts_headline to_jsonb to_json row_to_json array_to_json
mentions
jsonb_each jsonb_each_text jsonb_object_keys jsonb_array_elements jsonb_array_elements_text
jsonb_typeof jsonb_array_length jsonb_extract_path jsonb_extract_path_text
jsonb_agg jsonb_build_object jsonb_build_array jsonb_object_agg jsonb_strip_nulls jsonb_pretty
jsonb_path_exists jsonb_path_match jsonb_path_query jsonb_path_query_array jsonb_path_query_first
json_agg json_each json_each_text json_object_keys json_array_elements json_array_elements_text
json_typeof json_array_length json_extract_path json_extract_path_text
json_build_object json_build_array json_object_agg json_strip_nulls
int4range daterange numrange lower_inc upper_inc isempty
corr covar_pop covar_samp regr_slope regr_intercept regr_r2 regr_count regr_avgx regr_avgy
grouping
record_keys source_key link_key link_candidates
""".split())
# record_keys (12-06, migration 0111, ``plx_ops`` on the door's path): a link array's records
# at any data version (``operating.record_handles``), IMMUTABLE and LEAKPROOF, index-served;
# source_key (migration 0131, the same path): a source row's record key in that form
# (``raw_sources.source_key``), its table named by a literal (``_source_key_call``);
# link_key (migration 0134, the same path, LEAKPROOF by 0135): a cell's loose link key, the
# expression the raw copies' link-key indexes are over (``operating.rel_rows``);
# link_candidates (0136): a copy's row keys by those indexes, executable by the internal read
# roles only (a model's statement naming it is refused by Postgres)
# words a "(" may follow that are SQL syntax, never a call
SYNTAX = frozenset("""
in exists any all some over filter within as on and or not from join using by where
select then else when case lateral row array values is between like ilike similar
distinct group with union intersect except having limit offset order partition rows
range groups nulls asc desc end inner left right full outer cross natural escape to at
zone recursive materialized only fetch first next ties cast interval
""".split())
# DML/DDL/transaction/writable-CTE keywords forbidden anywhere as unquoted words.
# Statement-initial-only utility words that also appear routinely as safe column/CTE
# aliases (start, show, copy, load, release, set, call, transaction, security, import,
# prepare, lock, refresh) are rejected at statement start by the SELECT/WITH check (and
# blocked from execution as calls by FUNCTIONS and at the DB layer by READ ONLY +
# plx_sql_reader), while permitted as identifiers/aliases inside a SELECT/WITH query.
STATEMENT_WORDS = frozenset("""
insert update delete merge create alter drop truncate grant revoke do execute
deallocate listen notify unlisten vacuum analyze analyse cluster reindex
reset begin commit rollback savepoint discard into returning checkpoint reassign abort
""".split())
COMMAND_ONLY_WORDS = frozenset("""
start show copy load release set call transaction security import prepare lock refresh
""".split())
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LOCKING = re.compile(r"\bfor\s+(update|share|no\s+key|key\s+share)\b")
def _bad(message: str, hint: str | None = None) -> ToolError:
    return ToolError("invalid_sql", message, hint)


def _strip_comments(sql: str) -> str:
    """Strip SQL ``--`` line comments and PostgreSQL nested ``/* ... */`` block comments
    outside single-quoted strings and double-quoted identifiers (replacing each comment with
    a single space so adjacent tokens never merge). Rejects unclosed ``/*`` block comments."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while True:
                j = sql.find("'", j)
                if j < 0:
                    raise _bad("unterminated string")
                if sql.startswith("''", j):
                    j += 2
                    continue
                break
            out.append(sql[i:j + 1])
            i = j + 1
        elif ch == '"':
            j = sql.find('"', i + 1)
            if j < 0:
                raise _bad("unterminated quoted name")
            out.append(sql[i:j + 1])
            i = j + 1
        elif sql.startswith("--", i):
            nl = sql.find("\n", i + 2)
            cr = sql.find("\r", i + 2)
            if nl >= 0 and cr >= 0:
                end = min(nl, cr)
            else:
                end = nl if nl >= 0 else cr
            if end >= 0:
                out.append(sql[end])
                i = end + 1
            else:
                out.append(" ")
                i = n
        elif sql.startswith("/*", i):
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth != 0:
                raise _bad("unterminated block comment")
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _tokens(sql: str) -> list[tuple[str, str]]:
    """(kind, text) tokens: word, qident (quoted identifier, its text), string, punct."""
    sql = _strip_comments(sql)
    out, i, n = [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
        elif ch == "$":
            raise _bad("$ (parameters, dollar-quoted strings) is not allowed")
        elif ch == "\\":
            raise _bad("backslash is not allowed")
        elif ch == "'":
            if out and out[-1][0] == "word" and out[-1][1].lower() in ("e", "u&", "u") \
                    and sql[i - 1] not in " \t\r\n(":
                raise _bad("escape strings (E'...', U&'...') are not allowed")
            j = i + 1
            while True:
                j = sql.find("'", j)
                if j < 0:
                    raise _bad("unterminated string")
                if sql.startswith("''", j):
                    j += 2
                    continue
                break
            out.append(("string", sql[i + 1:j].replace("''", "'")))
            i = j + 1
        elif ch == '"':
            j = sql.find('"', i + 1)
            if j < 0:
                raise _bad("unterminated quoted name")
            name = sql[i + 1:j]
            if '"' in name or not name:
                raise _bad("quoted names may not hold quotes")
            out.append(("qident", name))
            i = j + 1
        elif ch == "&" and out and out[-1] == ("word", "U") or ch == "&" and out \
                and out[-1] == ("word", "u"):
            raise _bad("U& escapes are not allowed")
        elif _WORD.match(sql, i):
            m = _WORD.match(sql, i)
            out.append(("word", m.group(0)))
            i = m.end()
        elif sql.startswith("::", i):
            out.append(("punct", "::"))
            i += 2
        else:
            out.append(("punct", ch))
            i += 1
    return out


def qualified_schemas(sql: str, among: "Iterable[str]") -> frozenset[str]:
    """The schemas of ``among`` the statement qualifies a name with (``schema.relation``),
    lower-cased, as ``check`` reads its tokens (a quoted name included); none for a
    statement that cannot be read (``check`` refuses it by name)."""
    wanted = {str(s).lower() for s in among}
    try:
        tokens = _tokens(sql)
    except ToolError:
        return frozenset()
    return frozenset(tok.lower() for i, (kind, tok) in enumerate(tokens[:-1])
                     if kind in ("word", "qident") and tok.lower() in wanted
                     and tokens[i + 1] == ("punct", "."))


def _column_list(tokens: list[tuple[str, str]], idx: int) -> bool:
    """Whether ``name (`` at ``idx`` is a column list, never a call: a CTE's
    (``WITH r(n) AS (``, after WITH, RECURSIVE or a comma) or a FROM item's alias without
    AS (``unnest(x) f(a)``, ``customers c(a, b)``). The parentheses must hold bare names
    separated by commas; in either place a call is not valid SQL, so nothing runs there."""
    j, names = idx + 2, 0
    while j < len(tokens):
        kind, tok = tokens[j]
        if kind not in ("word", "qident"):
            return False
        names += 1
        j += 1
        if j < len(tokens) and tokens[j] == ("punct", ","):
            j += 1
            continue
        break
    if not names or j >= len(tokens) or tokens[j] != ("punct", ")"):
        return False
    after = tokens[j + 1:j + 4]
    prev = tokens[idx - 1] if idx else ("", "")
    low = [(k, t.lower()) for k, t in after]
    if prev in (("punct", ","),) or (prev[0] == "word" and prev[1].lower() in (
            "with", "recursive")):
        # AS [NOT] [MATERIALIZED] ( : only a CTE reads like that
        rest = [t for k, t in low if k == "word"]
        if low[:1] == [("word", "as")] and (
                low[1:2] == [("punct", "(")] or low[1:3] == [("word", "materialized"),
                                                              ("punct", "(")]
                or rest[1:3] == ["not", "materialized"]):
            return True
        return False
    return prev == ("punct", ")") or (prev[0] in ("word", "qident")
                                      and prev[1].lower() in bv.VIEWS)


def _has_qualified_table(tokens: list[tuple[str, str]]) -> bool:
    """True when ``tokens`` names any schema-qualified relation (``FROM s.t``, ``JOIN s.t``,
    comma-join in a FROM list, or a 3-part ``s.t.c`` reference)."""
    # Track per-paren state: (in_from, is_call). Inside a function call like extract(... FROM x)
    # or jsonb_each_text(t.col), FROM/dots are expression arguments, not table references.
    stack: list[list[bool]] = [[False, False]]
    clause_ends = frozenset({
        "where", "group", "order", "having", "limit", "offset", "union", "intersect",
        "except", "window", "fetch", "for", "on", "using", "set", "returning", "values",
    })
    n = len(tokens)
    for idx, (kind, tok) in enumerate(tokens):
        if kind == "punct" and tok == ".":
            prev = tokens[idx - 1] if idx else ("", "")
            nxt = tokens[idx + 1] if idx + 1 < n else ("", "")
            nxt2 = tokens[idx + 2] if idx + 2 < n else ("", "")
            if nxt2 == ("punct", ".") and prev[0] in ("word", "qident") and nxt[0] in ("word", "qident"):
                return True
            if stack[-1][0] and not stack[-1][1]:
                if prev[0] in ("word", "qident") and nxt[0] in ("word", "qident"):
                    return True
            continue
        if kind == "punct" and tok == "(":
            prev = tokens[idx - 1] if idx else ("", "")
            is_call = (
                prev[0] in ("word", "qident")
                and not (prev[0] == "word" and prev[1].lower() in SYNTAX)
                and not (prev[0] == "word" and prev[1].lower() == "as")
            )
            parent_from = stack[-1][0] and not stack[-1][1]
            stack.append([parent_from and not is_call, is_call])
            continue
        if kind == "punct" and tok == ")":
            if len(stack) > 1:
                stack.pop()
            continue
        if kind != "word":
            continue
        low = tok.lower()
        if stack[-1][1]:
            continue
        if low in ("select", "with", "values"):
            stack[-1][0] = False
        elif low == "from":
            prev = tokens[idx - 1] if idx else ("", "")
            if not (prev[0] == "word" and prev[1].lower() == "distinct"):
                stack[-1][0] = True
        elif low == "join":
            stack[-1][0] = True
        elif low in clause_ends:
            stack[-1][0] = False
    return False


def check_where(clause: Any, view: str = "t") -> str:
    """Validate a bare SQL WHERE predicate against ``invalid_sql`` and schema-qualified refs."""
    if not isinstance(clause, str) or not clause.strip():
        raise _bad("WHERE condition must be non-empty SQL text")
    if "\x00" in clause:
        raise _bad("the condition holds a NUL character")
    text = _strip_comments(clause).strip()
    if not text:
        raise _bad("WHERE condition must be non-empty SQL text")
    tokens = _tokens(text)
    depth = 0
    forbidden_top = frozenset({
        "select", "union", "intersect", "except", "group", "having", "order",
        "limit", "offset", "for", "into", "returning", "with", "fetch",
    })
    for idx, (kind, tok) in enumerate(tokens):
        if kind == "punct" and tok == "(":
            depth += 1
        elif kind == "punct" and tok == ")":
            depth -= 1
            if depth < 0:
                raise _bad("unbalanced parentheses in WHERE condition")
        elif depth == 0 and kind == "word":
            low = tok.lower()
            prev = tokens[idx - 1] if idx else ("", "")
            if low in forbidden_top or (low == "from" and not (prev[0] == "word" and prev[1].lower() == "distinct")):
                raise _bad(f"'{tok}' is not allowed in a WHERE condition")
    if depth != 0:
        raise _bad("unbalanced parentheses in WHERE condition")
    check(f"SELECT 1 FROM {view} WHERE ({text})", bare_views=True)
    return text


def check(sql: Any, *, schemas: frozenset[str] = frozenset(),
          allowed_schema: "str | Iterable[str]" = "", bare_views: bool = False) -> str:
    """The statement as it will run (one trailing ``;`` dropped), or ``invalid_sql``.
    ``allowed_schema``: the schema (or schemas) a name may be qualified with; Postgres's
    grants decide what the role reads in any of them. No statement is refused for how slow
    it may be (owner 12-08): a runaway is stopped by the safety ceiling (``operating.runaway``)."""
    allowed = {allowed_schema} if isinstance(allowed_schema, str) else set(allowed_schema)
    if not isinstance(sql, str) or not sql.strip():
        raise _bad("sql is one SELECT statement as text")
    if "\x00" in sql:
        raise _bad("the statement holds a NUL character")
    text = _strip_comments(sql).strip()
    if text.endswith(";"):
        text = text[:-1].rstrip()
    tokens = _tokens(text)
    if not tokens or tokens[0][0] != "word" or tokens[0][1].lower() not in ("select", "with"):
        raise _bad("only a SELECT (or WITH ... SELECT) is allowed")
    flat = " ".join(t.lower() for k, t in tokens if k == "word")
    if _LOCKING.search(flat):
        raise _bad("locking clauses (FOR UPDATE / SHARE) are not allowed")
    if bare_views and _has_qualified_table(tokens):
        raise _bad("schema-qualified names are not allowed: read the views by their bare names",
                   "plx.sql {\"describe\": true} lists them")
    # Per-paren-depth GROUP BY state: 0 = outside GROUP BY, 1 = inside GROUP BY clause,
    # 2 = inside GROUPING SETS (...) of an active GROUP BY. ROLLUP/CUBE syntax is ONLY
    # permitted in states 1 or 2 (never in SELECT, WHERE, ORDER BY, or function args).
    gb_stack: list[int] = [0]
    gb_ends = frozenset({
        "having", "window", "order", "limit", "offset", "fetch",
        "union", "intersect", "except", "for", "select", "from", "where",
    })
    for idx, (kind, tok) in enumerate(tokens):
        if kind == "punct" and tok == ";":
            raise _bad("one statement per call: ';' is not allowed")
        if kind == "punct" and tok == "(":
            prev = tokens[idx - 1] if idx else ("", "")
            prev2 = tokens[idx - 2] if idx >= 2 else ("", "")
            in_gsets = (
                gb_stack[-1] in (1, 2)
                and prev[0] == "word" and prev[1].lower() == "sets"
                and prev2[0] == "word" and prev2[1].lower() == "grouping"
            )
            gb_stack.append(2 if in_gsets else 0)
            continue
        if kind == "punct" and tok == ")":
            if len(gb_stack) > 1:
                gb_stack.pop()
            continue
        if kind not in ("word", "qident"):
            continue
        low = tok.lower()
        if kind == "word" and low in STATEMENT_WORDS:
            raise _bad(f"'{tok}' is not allowed: plx.sql reads with one SELECT")
        if low.startswith("pg_") or low == "information_schema" or low.startswith("reg") \
                and low in ("regclass", "regproc", "regprocedure", "regoper", "regoperator",
                            "regnamespace", "regrole", "regtype", "regconfig",
                            "regdictionary", "regcollation"):
            raise _bad(f"system catalog names ('{tok}') are not allowed")
        nxt = tokens[idx + 1] if idx + 1 < len(tokens) else ("", "")
        prev = tokens[idx - 1] if idx else ("", "")
        if kind == "word":
            if low == "by" and prev[0] == "word" and prev[1].lower() == "group":
                gb_stack[-1] = 1
            elif low in gb_ends and gb_stack[-1] == 1:
                gb_stack[-1] = 0
        if nxt == ("punct", ".") and low in schemas and low not in allowed:
            raise _bad(f"schema '{tok}' is not readable: read the views by their bare names",
                       "plx.sql {\"describe\": true} lists them")
        if nxt == ("punct", "(") and prev != ("punct", "::") and \
                not (prev[0] == "word" and prev[1].lower() == "as") and \
                not _column_list(tokens, idx):
            if kind == "word" and low in SYNTAX:
                continue
            if kind == "word" and low == "sets" and prev[0] == "word" \
                    and prev[1].lower() == "grouping":
                continue   # GROUP BY GROUPING SETS (...), never a call named sets
            if kind == "word" and low in ("rollup", "cube") and gb_stack[-1] in (1, 2) and (
                prev in (("punct", ","), ("punct", "("))
                or (prev[0] == "word" and prev[1].lower() in ("by", "distinct", "all"))
            ):
                continue   # GROUP BY ROLLUP (...) / GROUP BY CUBE (...) / GROUPING SETS (ROLLUP (...))
            if low not in FUNCTIONS:
                raise _bad(f"function '{tok}' is not allowed",
                           "allowed: plain aggregate, arithmetic, text, date, window and "
                           "full-text functions")
            if low == "source_key":
                _source_key_call(tokens, idx)
    return text


def _source_key_call(tokens: list[tuple[str, str]], idx: int) -> None:
    """``source_key('<schema>.<table>', <key>)`` names a source system's table by a literal:
    any other first argument would make the key of no record and match nothing, said
    nowhere, so it is refused before the statement runs (fail closed, loudly)."""
    from operating.pg import raw_sources
    arg = tokens[idx + 2] if idx + 2 < len(tokens) else ("", "")
    after = tokens[idx + 3] if idx + 3 < len(tokens) else ("", "")
    schema, dot, table = arg[1].partition(".") if arg[0] == "string" else ("", "", "")
    if not (dot and table and schema in raw_sources.VIEW_SCHEMAS and after == ("punct", ",")):
        raise _bad("source_key takes a source table as a literal and the row's _key: "
                   "source_key('<system>.<table>', _key)",
                   "systems: " + ", ".join(raw_sources.VIEW_SCHEMAS))
