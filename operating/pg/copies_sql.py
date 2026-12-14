"""SQL over a business view row's ``value_copies`` (``business_views.COPIES_DOC``) for a
reader that filters, counts, looks up or lists on a column whose copies state different
values: a number, date, flag or currency column is then EMPTY, a text column shows every
copy's text joined (``business_views.every_text``, "A / B": no value of its own, so a code
is matched on any copy's value, ``some_copy``). No copy is ever chosen: a row whose copies
disagree is kept apart (counted on its own, listed with every copy), never dropped by a
filter on the column and never counted under one copy's value.

``prop`` is the ontology property the column is read from (the key of ``value_copies``),
``alias`` the row's table alias. Both are code constants, never request text.

A reader that shows a row's cells reads its ``value_disputes`` and ``value_disputes_marked``
(``business_views.DISPUTES_DOC``: each column holding no one copy's value, with every copy's
statement) through ``disputes_select`` and says an empty cell's copies with ``said``
("Portal: On-Hold; FileMaker: Released"): the one place a blank-by-disagreement is stated,
never a silent blank and never one copy's value chosen.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
_COLUMN = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")
DISAGREE = "systems disagree: "
# between the copies' texts of a text column whose copies state different ones
# (``business_views.every_text``): the one definition, read by ``one_of``
JOIN_SEP = " / "


def _check(alias: str, prop: str) -> tuple[str, str]:
    # ``vc_`` names a listed copy inside these subqueries: never a row's alias
    if not _NAME.match(alias or "") or not _NAME.match(prop or "") or alias == "vc_":
        raise ValueError(f"copies_sql: not a name: {alias!r}, {prop!r}")
    return alias, prop


def copies_of(alias: str, prop: str) -> str:
    """The row's copies of ``prop`` as a jsonb array (empty when none are listed)."""
    a, p = _check(alias, prop)
    return (f"(CASE WHEN jsonb_typeof({a}.value_copies -> '{p}') = 'array' "
            f"THEN {a}.value_copies -> '{p}' ELSE '[]'::jsonb END)")


def disputed(alias: str, column: str, prop: str) -> str:
    """True when ``column`` holds no one copy's value because the copies listed for ``prop``
    state different values (two or more distinct values, case and spacing aside): it is
    empty (a number, date, flag, currency) or every copy's text joined (a text column), so
    it equals none of the copies' values."""
    a, _p = _check(alias, prop)
    _check(alias, column)
    return (f"((SELECT count(DISTINCT lower(btrim(vc_ ->> 'value'))) "
            f"FROM jsonb_array_elements({copies_of(alias, prop)}) vc_ "
            f"WHERE vc_ ->> 'value' IS NOT NULL) > 1 AND ({a}.{column} IS NULL OR NOT EXISTS "
            f"(SELECT 1 FROM jsonb_array_elements({copies_of(alias, prop)}) vc_ "
            f"WHERE lower(btrim(vc_ ->> 'value')) = lower(btrim({a}.{column}::text)))))")


def disagreement(alias: str, column: str, prop: str) -> str:
    """'systems disagree: filemaker X vs portal Y' (every copy's system and value) for a row
    whose ``column`` holds no one copy's value because its copies differ (``disputed``),
    else NULL."""
    return (f"(CASE WHEN {disputed(alias, column, prop)} THEN '{DISAGREE}' || "
            f"(SELECT string_agg(DISTINCT (vc_ ->> 'system') || ' ' || (vc_ ->> 'value'), ' vs ' "
            f"ORDER BY (vc_ ->> 'system') || ' ' || (vc_ ->> 'value')) "
            f"FROM jsonb_array_elements({copies_of(alias, prop)}) vc_ "
            f"WHERE vc_ ->> 'value' IS NOT NULL) END)")


def some_copy(alias: str, prop: str, value_sql: str) -> str:
    """True when one or more of the row's copies of ``prop`` states a value meeting
    ``value_sql`` (an SQL condition on ``v``: the copy's value as text)."""
    return (f"EXISTS (SELECT 1 FROM jsonb_array_elements({copies_of(alias, prop)}) vc_, "
            f"LATERAL (SELECT vc_ ->> 'value' AS v) x WHERE {value_sql})")


def one_of(column: str, value_sql: str) -> str:
    """True when text ``column`` (``alias.column``) states ``value_sql``, or holds every
    copy's text joined (``JOIN_SEP``) and one of them is it: a code is matched on any copy's
    value. ``value_sql``: one value (``%(code)s``)."""
    col = _column(column)
    return (f"({col} = {value_sql} OR (strpos({col}, '{JOIN_SEP}') > 0 AND {value_sql} = "
            f"ANY(string_to_array({col}, '{JOIN_SEP}'))))")


def one_of_any(column: str, array_sql: str) -> str:
    """``one_of`` for a list of values (``array_sql``: a text array, ``%(codes)s``)."""
    col = _column(column)
    return (f"({col} = ANY({array_sql}) OR (strpos({col}, '{JOIN_SEP}') > 0 AND "
            f"string_to_array({col}, '{JOIN_SEP}') && {array_sql}::text[]))")


def _column(column: str) -> str:
    if not _COLUMN.match(column or ""):
        raise ValueError(f"copies_sql: not a column: {column!r}")
    return column


DISPUTES = ("value_disputes", "value_disputes_marked")
# between the copies ``said`` states, and between a copy's system and its value
SAID_SEP = "; "


def disputes_select(alias: str) -> str:
    """The select-list part reading a row's disputed columns (``DISPUTES``) of a door view
    aliased ``alias``. Read as whole-row reads (``to_jsonb(alias) -> 'value_disputes'``),
    which ``row_reads.resolve`` turns into the plain column against the read's own catalog,
    or NULL where the view was built before the column existed: the same text runs on
    either layout. A marked copy's column the reader may not read is NULL (the door)."""
    a, _p = _check(alias, "value_disputes")
    return ", ".join(f"to_jsonb({a}) -> '{c}' AS {c}" for c in DISPUTES)


def _listed(raw: Any) -> Mapping[str, Any]:
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError:
            # a value that is no JSON object is never read as one: said as unreadable
            raise ValueError("value_disputes: not a JSON object") from None
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("value_disputes: not a JSON object")
    return raw


def disputed_copies(row: Mapping[str, Any], column: str) -> list[Mapping[str, Any]]:
    """Every copy's statement the reader may read for ``column`` of ``row`` (a dict holding
    ``DISPUTES``, either as JSON text or parsed): the plain copies, then the marked ones
    the reader's door shows; [] when the column is not disputed."""
    out: list[Mapping[str, Any]] = []
    for key in DISPUTES:
        got = _listed(row.get(key)).get(column)
        if isinstance(got, list):
            out.extend(c for c in got if isinstance(c, Mapping))
    return out


def said(row: Mapping[str, Any], column: str) -> str | None:
    """``column``'s copies as each states it with its system, in the order listed:
    "Portal: On-Hold; FileMaker: Released" (a copy's currency or unit after its value, as
    stated); None when the column is not disputed for this reader. Two copies saying the
    same words are said once. Nothing is chosen, merged or reworded: the values are the
    sources' own text."""
    from operating.record_identity import SYSTEM_WORDS
    words: list[str] = []
    for copy in disputed_copies(row, column):
        value = copy.get("value")
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        system = str(copy.get("system") or "")
        text = " ".join(str(value).split())
        tail = " ".join(str(copy[k]) for k in ("currency", "unit") if copy.get(k))
        one = f"{SYSTEM_WORDS.get(system, system or 'unnamed system')}: {text}" + (
            f" {tail}" if tail else "")
        if one not in words:
            words.append(one)
    return SAID_SEP.join(words) or None
