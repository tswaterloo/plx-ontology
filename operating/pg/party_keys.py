"""One business behind several party rows: ``party_handles`` of ``suppliers`` and
``customers``, every row of the same business by name or mail domain (11-22: a supplier's
overdue Sage balance sat on one Atlas Containers row and its statement mail on another, so
"has anyone emailed them" found nothing).

Never a merge for ``party_handles``: each row keeps its own codes, copies and handle
(identity stays the merge rule's, ``business_views.party_merge`` / ``merge_same_code_name``);
``party_handles`` only says which rows to read together, so a join of mail, balances or orders
over ``party_handles`` reaches all of them. Two rules, read from the rows themselves (no name
or domain is written here) and conservative:

* **Name**: the same name once read the way people write it: a parenthesised part and a
  trailing payment or currency word are how Sage names a vendor's payment method or account
  (``P.R. RESOURCES (EFT)``, ``PK CHEM INDUSTRIES - EFT``), not the business; then
  ``identity_scoring.normalize_name`` (case, punctuation, legal suffixes). A name of
  generic words only (``sender_parties._GENERIC``, ``message_parties.FUNCTION_WORDS``)
  joins nothing.
* **Domain**: the same registrable domain in the rows' email or website, never a shared
  mail provider, a domain held under more than ``MAX_DOMAIN_NAMES`` different names (a
  parent, a forwarder, our own), and only when the two names share a word of at least
  ``MIN_WORD`` letters that is not generic (a factoring company writing from its client's
  domain stays apart).

A group larger than ``MAX_GROUP`` rows joins nothing (a placeholder name many rows carry).
Stdlib only."""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Iterable, Mapping, Sequence

MAX_DOMAIN_NAMES = 3
MAX_GROUP = 12
MIN_WORD = 4
PAYMENT_WORDS = frozenset({"eft", "ach", "cad", "usd", "us", "wire"})
_ADDR = re.compile(r"[A-Za-z0-9._%+'-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_PAREN = re.compile(r"\([^()]*\)?")
HANDLES_DOC = ("every row of the same business, this one included (the same name as people "
               "write it, or the same mail domain; never merged: each keeps its own codes "
               "and copies). Join through it to reach all of them: mail by e.{kind}s && "
               "party_handles, balances, invoices and orders by {kind}_handle = "
               "ANY(party_handles)")


def _generic() -> frozenset:
    from ontology.sender_parties import _GENERIC
    from operating.pg.message_parties import FUNCTION_WORDS
    return _GENERIC | FUNCTION_WORDS


def name_key(name: object) -> str:
    """The name as one business is written (``Name`` rule); '' when it names nothing."""
    from ontology.identity_scoring import normalize_name
    if not isinstance(name, str):
        return ""
    words = normalize_name(_PAREN.sub(" ", name)).split()
    while words and words[-1] in PAYMENT_WORDS:
        words.pop()
    generic = _generic()
    if not words or all(w in generic or len(w) < 2 for w in words):
        return ""
    return " ".join(words)


def _domains(email: object, website: object) -> set[str]:
    from ontology import mentions
    held = {m.group(1).lower() for m in _ADDR.finditer(email if isinstance(email, str) else "")}
    site = mentions.website_domain(website)
    if site:
        held.add(site)
    return {d for d in (mentions.registrable_domain(h) for h in held)
            if d and not mentions.shared_mail_domain(d)}


def _words(key: str) -> set[str]:
    generic = _generic()
    return {w for w in key.split() if len(w) >= MIN_WORD and w not in generic}


def groups(rows: Iterable[Mapping[str, object]]) -> dict[str, list[str]]:
    """handle -> every handle of its business, sorted (itself included), for rows
    ``{"handle", "name", "email", "website"}``; ``name`` is one name or every name the
    row's copies state (a row whose copies name it differently shows no name)."""
    rows = [r for r in rows if isinstance(r.get("handle"), str)]
    parent = {r["handle"]: r["handle"] for r in rows}

    def find(h: str) -> str:
        while parent[h] != h:
            parent[h] = parent[parent[h]]
            h = parent[h]
        return h

    def join(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    def names(raw: object) -> tuple[str, ...]:
        said = raw if isinstance(raw, (list, tuple, set, frozenset)) else (raw,)
        return tuple(sorted({k for n in said if (k := name_key(n))}))
    keys = {r["handle"]: names(r.get("name")) for r in rows}
    by_name: dict[str, list[str]] = defaultdict(list)
    by_domain: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        for key in keys[r["handle"]]:
            by_name[key].append(r["handle"])
        for d in _domains(r.get("email"), r.get("website")):
            by_domain[d].append(r["handle"])
    for held in by_name.values():
        for h in held[1:]:
            join(held[0], h)

    def words(h: str) -> set[str]:
        return set().union(*(_words(k) for k in keys[h])) if keys[h] else set()
    for held in by_domain.values():
        if len({keys[h] for h in held}) > MAX_DOMAIN_NAMES:
            continue
        for i, a in enumerate(held):
            for b in held[i + 1:]:
                if words(a) & words(b):
                    join(a, b)
    members: dict[str, list[str]] = defaultdict(list)
    for h in parent:
        members[find(h)].append(h)
    out: dict[str, list[str]] = {}
    for held in members.values():
        kept = sorted(held) if len(held) <= MAX_GROUP else None
        for h in held:
            out[h] = kept if kept is not None else [h]
    return out


def fill(rows: Sequence[object]) -> None:
    """Set ``party_handles`` on built view rows (``business_views.Row``: values name, email,
    website and the row's handle) and read every other row of the group into that column
    (its records' audience keys and markings are the column's own class)."""
    got = groups({"handle": r.handle, "name": _names(r),
                  "email": r.values.get("email"), "website": r.values.get("website")}
                 for r in rows)
    by_handle = {r.handle: r for r in rows}
    for row in rows:
        held = got.get(row.handle) or [row.handle]
        row.values["party_handles"] = held
        for other in held:
            if other == row.handle:
                continue
            for oid in by_handle[other].objects:
                row.read_record(oid, "*", column="party_handles")


def _names(row: object) -> list[str]:
    """Every name the row's own copies state (its ``name`` column is empty where they
    differ), else the column's value."""
    said = [str(c.value) for rec in getattr(row, "members", ()) for c in
            rec.cells.get("name", ()) if c.value not in (None, "")]
    shown = row.values.get("name")
    return said + ([str(shown)] if shown and str(shown) not in said else [])


def merge_same_code_name(
    recs: Mapping[str, object],
    code: Mapping[str, str],
    name: Mapping[str, str],
    *,
    record_system: str,
    never_authority: frozenset[str],
    system_of: object,
    bc_company: object,
    non_generic: object,
    union: object,
    find: object,
    rule_of: dict[str, set[str]],
) -> None:
    """Collapse cross-system and BC multi-company copies sharing identical non-empty code AND
    identical non-generic normalized name. Never merges two system-of-record (Sage) clusters,
    two records in the same ``(system, bc_company)`` slot, pre-merged clusters occupying any
    common slot (including an undetermined BC company), or ``never_authority`` records."""
    by_key: dict[tuple[str, str], list[tuple[tuple[str, str], str]]] = defaultdict(list)
    bc_unknown_keys: set[tuple[str, str]] = set()
    for oid in sorted(recs):
        rec = recs[oid]
        if rec.lineages & never_authority:  # type: ignore[attr-defined]
            continue
        c, nm = code[oid], name[oid]
        if not c or not non_generic(nm):    # type: ignore[operator]
            continue
        sys = system_of(rec.binding)        # type: ignore[operator,attr-defined]
        if sys == "bc":
            comp = bc_company(rec)          # type: ignore[operator]
            if not comp:
                bc_unknown_keys.add((c, nm))
                continue
            slot = ("bc", comp)
        else:
            slot = (sys, "")
        by_key[(c, nm)].append((slot, oid))
    for key, entries in sorted(by_key.items()):
        if key in bc_unknown_keys:
            entries = [(slot, oid) for slot, oid in entries if slot[0] != "bc"]
        if len(entries) < 2:
            continue
        by_slot: dict[tuple[str, str], list[str]] = defaultdict(list)
        for slot, oid in entries:
            by_slot[slot].append(oid)
        if len(by_slot) < 2 or any(len(oids) > 1 for oids in by_slot.values()):
            continue
        reps = [oids[0] for _slot, oids in sorted(by_slot.items())]
        roots = {find(oid) for oid in reps}  # type: ignore[operator]
        if len(roots) < 2:
            continue
        cluster_recs: dict[str, list[object]] = defaultdict(list)
        for oid, r in recs.items():
            rt = find(oid)                  # type: ignore[operator]
            if rt in roots:
                cluster_recs[rt].append(r)
        sage_roots = {rt for rt, members in cluster_recs.items()
                      if any(system_of(m.binding) == record_system for m in members)}  # type: ignore[operator,attr-defined]
        if len(sage_roots) > 1:
            continue
        # Refuse if distinct clusters share any (system, bc_company) slot (ignoring staging),
        # or if one cluster holds an undetermined BC company while another holds any BC record.
        slot_roots: dict[tuple[str, str], set[str]] = defaultdict(set)
        bc_any_roots: set[str] = set()
        bc_blank_roots: set[str] = set()
        for rt, members in cluster_recs.items():
            for m in members:
                if m.lineages & never_authority:  # type: ignore[attr-defined]
                    continue
                msys = system_of(m.binding)  # type: ignore[operator,attr-defined]
                if msys == "bc":
                    comp = bc_company(m)     # type: ignore[operator]
                    bc_any_roots.add(rt)
                    if not comp:
                        bc_blank_roots.add(rt)
                        slot_roots[("bc", "")].add(rt)
                    else:
                        slot_roots[("bc", comp)].add(rt)
                else:
                    slot_roots[(msys, "")].add(rt)
        if any(len(rts) > 1 for rts in slot_roots.values()):
            continue
        if bc_blank_roots and len(bc_any_roots) > 1:
            continue
        first = reps[0]
        for other in reps[1:]:
            if find(first) == find(other):  # type: ignore[operator]
                continue
            if union(first, other, True):   # type: ignore[operator]
                rule_of[first].add("same_code_and_name")
