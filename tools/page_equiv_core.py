"""Pure page-equivalence diff/classification helpers (no dynamic imports).

Shared by ``tools.page_equiv``, ``tools.history_equiv`` and their tests so non-CLI
callers stay decoupled from ``page_equiv.source``'s dynamic ``module:function`` loader.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping, Sequence

from tools import cold_probe as cp

OWNER = "owner"
PARTNER = "partner-case"
PERMISSION_KINDS = frozenset({"stored_extra", "withheld"})
Page = Mapping[str, Sequence[Any]]


def key_of(item: Any) -> str:
    if isinstance(item, Mapping):
        if isinstance(item.get("handle"), str):
            return item["handle"]
        v = item.get("v")
        if isinstance(v, Mapping) and isinstance(v.get("handle"), str):
            return v["handle"]
    return json.dumps(item, sort_keys=True, default=str)


def _withheld_differs(a: Any, b: Any) -> bool:
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        if a.get("withheld") != b.get("withheld"):
            return True
        return any(_withheld_differs(a.get(k), b.get(k)) for k in set(a) & set(b))
    return (a is None) != (b is None)


def classify(old: Page, new: Page) -> list[dict[str, Any]]:
    """Every difference between two pages, per section and item, classified."""
    out: list[dict[str, Any]] = []
    for section in sorted(set(old) | set(new)):
        o, n = list(old.get(section) or ()), list(new.get(section) or ())
        ok, nk = [key_of(i) for i in o], [key_of(i) for i in n]
        om, nm = dict(zip(ok, o)), dict(zip(nk, n))
        for k in ok:
            if k not in nm:
                out.append({"section": section, "kind": "stored_missing", "key": k})
        for k in nk:
            if k not in om:
                out.append({"section": section, "kind": "stored_extra", "key": k})
        changed = False
        for k in ok:
            if k in nm and cp.canonical(om[k]) != cp.canonical(nm[k]):
                changed = True
                out.append({"section": section, "key": k,
                            "kind": "withheld" if _withheld_differs(om[k], nm[k]) else "value",
                            "diff": cp.differences(cp.canonical(om[k]), cp.canonical(nm[k]))})
        common_o = [k for k in ok if k in nm]
        common_n = [k for k in nk if k in om]
        if not changed and common_o != common_n:
            out.append({"section": section, "kind": "order", "key": "*"})
    return out


def sections_of(body: bytes) -> dict[str, list]:
    got = json.loads(body or b"null")
    if isinstance(got, Mapping) and isinstance(got.get("sections"), Mapping):
        return {k: v if isinstance(v, list) else [v] for k, v in got["sections"].items()}
    return {"body": [got]}


def compare(readers: Sequence[cp.Session], ids: Mapping[str, Sequence[str]], rtype: str,
            old: Callable, new: Callable) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """Counts {same, different, old_failed} over (reader, record) and the differences."""
    counts = {"same": 0, "different": 0, "old_failed": 0}
    found: list[dict[str, Any]] = []
    for sess in readers:
        if sess.missing:
            raise cp.Usage(sess.missing)
        for rid in ids.get(sess.name, ()):
            try:
                os_, op = old(sess, rtype, rid)
            except Exception as err:  # noqa: BLE001 - counted as old_failed and listed below
                os_, op = f"error {type(err).__name__}", {}
            if os_ not in (200, 404):
                counts["old_failed"] += 1
                found.append({"reader": sess.name, "record": rid, "old_status": os_})
                continue
            ns, np_ = new(sess, rtype, rid)
            if ns not in (200, 404):
                diffs = [{"section": "*", "kind": "stored_missing", "key": f"new status {ns}"}]
            else:
                diffs = classify(op, np_)
            if diffs:
                counts["different"] += 1
                found.append({"reader": sess.name, "record": rid, "diffs": diffs})
            else:
                counts["same"] += 1
    return counts, found


def permission_findings(found: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [f for f in found if f.get("reader") != OWNER
            and any(d["kind"] in PERMISSION_KINDS for d in f.get("diffs") or ())]
