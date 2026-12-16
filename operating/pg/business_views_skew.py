"""A refresh's link settle: the views it built hold links that resolve, or it says which do not.

A view's link column (``po_handle``, ``supplier_handle``: ``business_views_links.LINK_TARGETS``)
holds the handle of a row of another view, and a handle names one VERSION of a record. The
views of one refresh are read side by side and one after the other, each in its own
transactions, over half an hour; the delta writes the store meanwhile. 12-15 live: the delta
gave 5,624 Portal purchase orders new versions at 1:10 PM ET while a refresh ran; that run
had built ``purchase_orders`` at 12:44 (the old versions) and built ``receipts``,
``receipt_lines``, ``lots``, ``supplier_invoices``, ``freight_bills`` and the certificates at
1:12 (the new ones): 1,534 receipts named an order no ``purchase_orders`` row held until the
next run rebuilt it 75 minutes later, and the link-coverage alarm opened. Both views had read
the store correctly; they had read it at different times.

So after a refresh has built its views, every link that has an end among them is measured by
``link_sql`` (the one reading of a link, also ``column_health``'s): its rows naming a handle
the target view does not hold. A view of such a link whose inputs moved in the change feed
after its build's mark (``feed_moved``, the one feed test of ``stale_views``) read a store
the other end may not have read: both ends are built once more, in the same run, and the
links measured again. A link that does not resolve while neither end's inputs moved is not a
version skew (a record the target view does not list): it is reported, never rebuilt.
Whatever still does not resolve after the settle is said in the run's output (``left``) and
in the journal; the next run rebuilds any view whose inputs moved (the feed), as always."""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from operating.pg.business_views_access import feed_moved
from operating.pg.business_views_links import link_sql, links_of


def _links(views: Mapping[str, Any], name: str) -> dict[str, str]:
    v = views[name]
    return {c: t for c, t in links_of([(col.name, col.kind) for col in v.cols], name).items()
            if t in views}


def _tables(meta: Any, schema: str, names: Sequence[str]) -> set[str]:
    return {n for n, there in meta.execute(
        "SELECT n, to_regclass(%s || '.' || quote_ident(n)) IS NOT NULL FROM unnest(%s::text[]) n",
        (schema, list(names))).fetchall() if there}


def dangling(meta: Any, schema: str, views: Mapping[str, Any], ends: Sequence[str]
             ) -> dict[tuple[str, str, str], int]:
    """{(view, link column, target view): rows whose link names no row of the target} over
    every link with at least one end in ``ends`` whose two tables exist (0s included)."""
    ends = set(ends)
    pairs = {n: {c: t for c, t in _links(views, n).items() if n in ends or t in ends}
             for n in views if getattr(views[n], "fill", None) is None}
    pairs = {n: links for n, links in pairs.items() if links}
    there = _tables(meta, schema, sorted(set(pairs) | {t for ls in pairs.values()
                                                      for t in ls.values()}))
    out: dict[tuple[str, str, str], int] = {}
    for name, links in sorted(pairs.items()):
        links = {c: t for c, t in links.items() if name in there and t in there}
        if not links:
            continue
        got = meta.execute(link_sql(schema, name, links)).fetchone()
        for i, (col, target) in enumerate(links.items()):
            out[(name, col, target)] = int(got[1 + 2 * i]) - int(got[2 + 2 * i])
    return out


def moved(meta: Any, schema: str, views: Mapping[str, Any], names: Sequence[str]) -> set[str]:
    """The views of ``names`` whose inputs moved in the feed after their build's mark."""
    import json
    rows = meta.execute(f"SELECT view, notes FROM {schema}.state WHERE view = ANY(%s)",
                        (sorted(set(names)),)).fetchall()
    out = set()
    for name, notes in rows:
        notes = notes if isinstance(notes, dict) else json.loads(notes or "{}")
        if name in views and feed_moved(meta, views[name], notes):
            out.add(name)
    return out


def _said(counts: Mapping[tuple[str, str, str], int]) -> dict[str, int]:
    return {f"{v}.{c} -> {t}": n for (v, c, t), n in sorted(counts.items()) if n}


def settle(meta: Any, schema: str, views: Mapping[str, Any], built: Sequence[str],
           rebuild: Callable[[list[str]], Mapping[str, str]]) -> dict[str, Any]:
    """Measure the links with an end in ``built`` (the views this run built); build again,
    once, both ends of each link that does not resolve where an end's inputs moved since its
    build (``rebuild(names)`` returns {view: failure}); measure those links again. Returns
    the reading ({} when every link resolves): ``found`` and ``left`` ({"view.col -> target":
    rows}), ``rebuilt``, ``failed`` and ``not_skew`` (links that do not resolve while
    neither end moved: reported, never rebuilt)."""
    if not built:
        return {}
    found = {k: n for k, n in dangling(meta, schema, views, built).items() if n}
    if not found:
        return {}
    ends = sorted({v for v, _c, _t in found} | {t for _v, _c, t in found})
    stirred = moved(meta, schema, views, ends)
    skewed = {k: n for k, n in found.items() if k[0] in stirred or k[2] in stirred}
    out: dict[str, Any] = {"found": _said(found)}
    if len(skewed) < len(found):
        out["not_skew"] = _said({k: n for k, n in found.items() if k not in skewed})
    if not skewed:
        out["left"] = _said(found)
        return out
    redo = sorted({v for v, _c, _t in skewed} | {t for _v, _c, t in skewed})
    failed = dict(rebuild(redo) or {})
    out["rebuilt"] = [n for n in redo if n not in failed]
    if failed:
        out["failed"] = failed
    again = dangling(meta, schema, views, redo)   # a link with no end rebuilt: as found
    out["left"] = _said({k: again.get(k, n) for k, n in found.items()})
    return out
