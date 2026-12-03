"""Where else a shown hit's text lives (``search.chunks.dup_group``): the copies
of each duplicate cluster this reader may open, with their location.

The read carries the permission predicate inside its SQL (the reader's audience units
and held markings), and every copy then passes the item gate; a copy failing either is
never listed, counted or located. A cluster is a copy cluster only when it spans at most
``MAX_HANDLES`` items, and at most ``SHORT_MAX_HANDLES`` when its text is short (under
``MIN_BODY`` characters): a link line, a footer or a notification template is shared by
thousands of unrelated messages (measured on the live chunks: the largest clusters are
such fragments); its copies are then listed, at
most ``LIMIT`` per hit. Locations name the copy's audience unit (the label: a
mailbox, a site, a channel), which this reader may open.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from operating.search.retrievers import PERM, groups_table

MIN_BODY = 200
SHORT_MAX_HANDLES = 10   # a short text shared by more items is a template, not a copy
MAX_HANDLES = 200
LIMIT = 5
GATED = 20          # copies item-gated per hit at most (the count's ceiling)


def lookup(conn: Any, scope: Mapping[str, Any], groups: Sequence[str]
           ) -> dict[str, list[dict[str, Any]]]:
    """dup_group -> the readable copies (one row per source item: handle, kind, title,
    occurred_at, authority, audience_key, a body for the caller's same-text check) of
    each substantive, non-boilerplate cluster; a cluster outside those bounds maps to [].

    A cluster is read whole only when it can be a copy cluster: one holding more than
    ``MAX_HANDLES`` readable chunks is first checked for more than ``MAX_HANDLES`` readable
    items (``_over``: pages of its handles until that many are seen or it is read through),
    and such a template maps to [] unread. Reading a footer's cluster whole (86,342 chunks
    for one ranking's hit, live 12-03) took 4-20 s a ranking and ran into the search
    connection's statement limit (42 of 395 live rankings, 24 h: 3 s lost and no copies
    listed). The same clusters map to the same copies either way."""
    groups = sorted({g for g in groups if g})
    if not groups:
        return {}
    # the cluster rows (migration 0037) joined to their chunks on the text they were
    # grouped from: the permission predicate reads the chunk, a cluster row alone shows
    # nothing, a rewritten chunk's stale row is not a copy
    if groups_table(conn):
        source, key = ("search.chunk_groups g JOIN search.chunks c ON c.chunk_id = "
                       "g.chunk_id AND c.content_sha = g.content_sha", "g.dup_group")
    else:
        source, key = "search.chunks c", "c.dup_group"
    out: dict[str, list[dict[str, Any]]] = {g: [] for g in groups}
    # each cluster's readable chunks, up to one past MAX_HANDLES of them (no more read):
    # how many, and how many items they are from (all distinct: a template, decided)
    sized = conn.execute(
        f"SELECT x.grp, n.chunks, n.items FROM unnest(%(groups)s::text[]) x(grp) CROSS JOIN "
        f"LATERAL (SELECT count(*) AS chunks, count(DISTINCT h) AS items FROM (SELECT "
        f"c.source_handle AS h FROM {source} WHERE {key} = x.grp AND {PERM} LIMIT "
        f"{MAX_HANDLES + 1}) f) n", dict(scope, groups=groups)).fetchall()
    whole = [g for g, chunks, items in sized if chunks <= MAX_HANDLES
             or (items <= MAX_HANDLES and not _over(conn, scope, source, key, g))]
    rows = conn.execute(
        f"""SELECT {key}, c.source_handle, min(c.kind), min(c.title),
                   min(c.occurred_at), max(c.authority), min(c.audience_key),
                   max(length(c.body)), min(c.body)
            FROM {source}
            WHERE {key} = ANY(%(groups)s::text[]) AND {PERM}
            GROUP BY {key}, c.source_handle
            ORDER BY {key}, c.source_handle""",
        dict(scope, groups=whole)).fetchall() if whole else []
    for group, handle, kind, title, occurred, authority, key, length, body in rows:
        out[group].append({"handle": handle, "kind": kind, "title": title,
                           "occurred_at": occurred, "authority": authority,
                           "audience_key": key, "length": length or 0, "body": body})
    for group, members in out.items():
        if not members or len(members) > MAX_HANDLES or (
                len(members) > SHORT_MAX_HANDLES
                and max(m["length"] for m in members) < MIN_BODY):
            out[group] = []
    return out


# the first page of a large cluster's handles ``_over`` reads; each next page is 4x
OVER_PAGE = 1000


def _over(conn: Any, scope: Mapping[str, Any], source: str, key: str, group: str) -> bool:
    """Whether more than ``MAX_HANDLES`` readable items hold ``group``'s text: pages of its
    readable chunks' handles, each 4x the last, until more than that many distinct items
    are seen (True) or a page holds every chunk (the exact answer). A template shared by
    thousands of messages answers on its first page."""
    n = OVER_PAGE
    while True:
        got = conn.execute(f"SELECT c.source_handle FROM {source} WHERE {key} = %(grp)s "
                           f"AND {PERM} LIMIT %(n)s", dict(scope, grp=group, n=n)).fetchall()
        if len({r[0] for r in got}) > MAX_HANDLES:
            return True
        if len(got) < n:
            return False
        n *= 4


def location(audience_key: str | None, units: Mapping[str, Any]) -> str | None:
    """The unit label of a copy the reader may open (the ``_label``)."""
    if not audience_key:
        return None
    from operating.pg.permissions import _label
    return _label(audience_key, units.get(audience_key))


def also_in(hit: Mapping[str, Any], copies: Sequence[Mapping[str, Any]],
            item_allowed: Callable[[str], bool], units: Mapping[str, Any]
            ) -> dict[str, Any]:
    """The hit's ``also_in``: the other copies the item gate lets this reader open."""
    others = []
    for copy in [c for c in copies if c["handle"] != hit["handle"]][:GATED]:
        if item_allowed(copy["handle"]):   # past GATED nothing is checked or counted
            others.append(copy)
    return {"count": len(others), "handles": [c["handle"] for c in others[:LIMIT]],
            "copies": [{"handle": c["handle"], "kind": c["kind"],
                        "location": location(c["audience_key"], units) or c["kind"],
                        "occurred_at": (c["occurred_at"].isoformat()
                                        if hasattr(c["occurred_at"], "isoformat")
                                        else c["occurred_at"])}
                       for c in others[:LIMIT]]}
