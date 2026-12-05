"""How the products view joins an item's copies into one product (``product_clusters``):
identity links, the lead-linked same-code-and-name rule, and the Portal item the FileMaker
migration minted for a FileMaker bulk product. Read by ``operating.pg.business_views_supply``
(``product_things``), which keeps these names readable as its own."""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Mapping

from operating.pg import business_views as _bv
from operating.pg.business_views import Reader, Rec, Thing


def product_clusters(rd: Reader, recs: Mapping[str, Rec]) -> list[Thing]:
    """The products as real things: identity-linked copies are one (``Reader.clusters``),
    and so are copies a LEAD-tier identity link joins when both state the same item code
    AND the same name (11-23 live: 4,898 item codes stood on 10,438 rows; 5,391 of the 6,031
    same-code, same-name pairs are lead-linked), and a Portal item the FileMaker migration
    minted for a FileMaker bulk product joins that product (its own id names it). Two
    system-of-record (Sage) items are never joined; a never-authority lineage never joins
    by code and name. ``merged_by`` names the rules that joined a product."""
    things = rd.clusters("Product", recs)
    which = {r.object_id: i for i, t in enumerate(things) for r in t.members}
    parent = list(range(len(things)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    sage = [any(_bv.system_of(r.binding) == _bv.PARTY_MERGE["Customer"].record_system
                for r in t.members) for t in things]
    marks: dict[int, set[str]] = defaultdict(set)
    rules: dict[int, set[str]] = defaultdict(set)
    never = set(_bv.NEVER_AUTHORITY_LINEAGES)
    name = {oid: _bv._norm_name(r.cell("name").value if r.cell("name") else None)
            for oid, r in recs.items()}
    code = {oid: _bv._first_text(r, ("code", "erp_code")) for oid, r in recs.items()}
    for a, b, mk, _x, _tier in sorted(rd.link_rows(rd.identity_types("Product"),
                                                   (_bv.LEAD_TIER,))):
        if a not in recs or b not in recs or recs[a].lineages & never or recs[b].lineages & never:
            continue
        if not code[a] or code[a] != code[b] or not name[a] or name[a] != name[b]:
            continue
        ra, rb = find(which[a]), find(which[b])
        if ra == rb or (sage[ra] and sage[rb]):
            continue
        parent[ra] = rb
        sage[rb] = sage[rb] or sage[ra]
        marks[rb] |= marks.pop(ra, set()) | {mk}
        rules[rb] |= rules.pop(ra, set()) | {"same_code_and_name"}
    # A Portal item whose own id is a FileMaker bulk product's id as the Portal's migration
    # minted it (app_product id fm-bulk-{FM id}: identifier kind fm_bulk_product_id) is that
    # FileMaker bulk product's copy (batch records and AO lines name it, not the ETL copy):
    # one product. The key is the source's own id, never a staged value, so a staging
    # (never-authority) copy joins by it; it stays last among the copies (_member_sort_key).
    fm_bulk: dict[str, list[str]] = defaultdict(list)
    for oid, rec in recs.items():
        if rec.binding in FM_BULK_ID_BINDINGS:
            fm = _fm_bulk_id(oid)
            if fm is not None:
                fm_bulk[fm].append(oid)
    for fm, oids in sorted(fm_bulk.items()):
        fms = [o for o in oids if recs[o].binding == "portal.fm_bulk_product"]
        if len(fms) != 1:   # no FileMaker record, or two: nothing joined
            continue
        for oid in oids:
            ra, rb = find(which[oid]), find(which[fms[0]])
            if ra == rb or (sage[ra] and sage[rb]):
                continue
            parent[ra] = rb
            sage[rb] = sage[rb] or sage[ra]
            marks[rb] |= marks.pop(ra, set())
            rules[rb] |= rules.pop(ra, set()) | {"fm_migration_copy"}
    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(things)):
        groups[find(i)].append(i)
    out = []
    for root, idx in groups.items():
        if len(idx) == 1:
            out.append(things[idx[0]])
            continue
        members = sorted((r for i in idx for r in things[i].members),
                         key=_bv._member_sort_key)
        out.append(Thing(members, set().union(*(things[i].link_marks for i in idx)) | marks[root],
                         set().union(*(things[i].merged_by for i in idx)) | rules[root]))
    out.sort(key=lambda t: t.rep.object_id)
    return out


# the Product bindings keyed by a FileMaker bulk product id (product_clusters)
FM_BULK_ID_BINDINGS = ("portal.app_product", "portal.fm_bulk_product")


def _fm_bulk_id(object_id: str) -> str | None:
    """The FileMaker bulk product id a Product record's own source key states, normalised
    by the identifier grammar (fm-bulk-{integer}), else None."""
    from ontology import identifiers
    try:
        key = json.loads(object_id.split(":", 2)[2])
    except (IndexError, ValueError):
        return None
    value = key.get("id") if isinstance(key, dict) else None
    return identifiers.normalize("fm_bulk_product_id", value) if value is not None else None
