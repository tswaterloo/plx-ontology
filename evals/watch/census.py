"""The feature census: every page, API endpoint, Home module and Insights tile, enumerated from
the code (never a hand list), what each says it does, which check covers it, and what the
nightly walk saw when it opened it.

Enumerated:
* pages: ``app/src/app/**/page.tsx`` (route groups dropped); what it claims: the file's leading
  comment;
* endpoints: every ``@<router>.<method>("<path>")`` in ``operator_api`` (a router's prefix
  joined), read with ``ast``; what it claims: its docstring's first line; set against
  ``operator_api/openapi.json`` (an endpoint missing there is a contract gap);
* Home modules: ``MODULES`` in ``app/src/app/(w)/home-modules.ts``;
* Insights tiles: ``operator_api/insights_builtin.json`` and the served list (``GET /api/insights``).

Coverage, per feature, by the checks that read it against a truth or open it:
* ``numbers``: the number check (``operating/numbers_checks.py``) reads the endpoint or tile;
* ``ask_bank``: the Ask's question bank (the ask endpoint);
* ``walk``: the nightly walk opened it without a failure (pages, the endpoints pages called,
  GET endpoints read directly, Insights tiles read);
* ``tests``: a unit test names the endpoint path (said, but not counted as covered: a fixture is
  not the live app).
A feature with no ``numbers`` or ``ask_bank`` coverage is a blind spot for truth; one whose walk
failed is a blind spot for function.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import core

METHODS = {"get", "post", "put", "patch", "delete"}


def pages(root: Path) -> list[dict[str, Any]]:
    out = []
    base = root / "app" / "src" / "app"
    for f in sorted(base.rglob("page.tsx")):
        parts = [p for p in f.relative_to(base).parts[:-1] if not (p.startswith("(") and p.endswith(")"))]
        route = "/" + "/".join(parts)
        claims = []
        for line in f.read_text(errors="replace").splitlines()[:40]:
            s = line.strip()
            if s.startswith("//"):
                claims.append(s[2:].strip())
            elif claims and not s.startswith(("import", '"use', "'use")):
                break
        dynamic = "[" in route
        pattern = "^" + re.sub(r"\\\[[^/\]]+\\\]", "[^/]+", re.escape(route)) + "$" if dynamic else None
        out.append({"kind": "page", "id": route, "file": str(f.relative_to(root)), "dynamic": dynamic,
                    "pattern": pattern, "claims": " ".join(claims)[:400]})
    return out


def _prefixes(tree: ast.Module) -> dict[str, str]:
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            fn = node.value.func
            if (getattr(fn, "id", None) or getattr(fn, "attr", None)) == "APIRouter":
                pre = next((k.value.value for k in node.value.keywords if k.arg == "prefix"
                            and isinstance(k.value, ast.Constant)), "")
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        out[t.id] = pre
    return out


def endpoints(root: Path) -> list[dict[str, Any]]:
    out = []
    for f in sorted((root / "operator_api").rglob("*.py")):
        if "tests" in f.parts:
            continue
        try:
            tree = ast.parse(f.read_text(errors="replace"))
        except SyntaxError:
            continue
        pre = _prefixes(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for d in node.decorator_list:
                if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in METHODS
                        and d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str)):
                    continue
                owner = d.func.value.id if isinstance(d.func.value, ast.Name) else ""
                # a converter ({id:path}) is the same route as openapi writes it ({id})
                path = re.sub(r"\{(\w+):\w+\}", r"{\1}", pre.get(owner, "") + d.args[0].value)
                if not path.startswith("/"):
                    continue
                doc = (ast.get_docstring(node) or "").strip().split("\n\n")[0].replace("\n", " ")
                out.append({"kind": "endpoint", "id": f"{d.func.attr.upper()} {path}", "method": d.func.attr.upper(),
                            "path": path, "file": str(f.relative_to(root)), "function": node.name,
                            "claims": doc[:300], "params": "{" in path})
    seen, uniq = set(), []
    for e in out:
        if e["id"] not in seen:
            seen.add(e["id"])
            uniq.append(e)
    return uniq


def home_modules(root: Path) -> list[dict[str, Any]]:
    src = (root / "app" / "src" / "app" / "(w)" / "home-modules.ts").read_text(errors="replace")
    block = src[src.index("export const MODULES"):]
    block = block[block.index("= ["):]
    block = block[:block.index("\n];")]
    out = []
    for m in re.finditer(r'type:\s*"([^"]+)",\s*title:\s*"([^"]+)",\s*about:\s*"([^"]*)"', block):
        out.append({"kind": "home_module", "id": m.group(1), "title": m.group(2), "claims": m.group(3)})
    return out


def insights(root: Path) -> list[dict[str, Any]]:
    data = json.loads((root / "operator_api" / "insights_builtin.json").read_text())
    return [{"kind": "insight", "id": i["id"], "title": i.get("title", ""), "group": i.get("group", ""),
             "claims": str(i.get("about", ""))[:300]} for i in data.get("insights", [])]


def openapi_paths(root: Path) -> set[str]:
    data = json.loads((root / "operator_api" / "openapi.json").read_text())
    return {f"{m.upper()} {p}" for p, ops in data.get("paths", {}).items() for m in ops if m in METHODS}


def _literals(files: Iterable[Path]) -> str:
    return "\n".join(f.read_text(errors="replace") for f in files if f.exists())


def _api_literals(src: str) -> set[str]:
    """The API paths a checker's source reads: string literals shaped like a route (relative to
    /api/), an f-string's {expression} standing for one segment, the query string dropped."""
    out = set()
    for lit in re.findall(r'f?"([a-z][a-z0-9_\-]*(?:/[a-z0-9_\-{}()\[\]., \']*)*)(?:\?[^"]*)?"', src):
        out.add(re.sub(r"\{[^}]*\}", "x", lit).rstrip("/"))
    return out


def _template_rx(path: str) -> re.Pattern[str]:
    return re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path)) + "$")


def static(root: Path) -> dict[str, Any]:
    feats = pages(root) + endpoints(root) + home_modules(root) + insights(root)
    spec = openapi_paths(root)
    numbers_src = _literals([root / "operating" / "numbers_checks.py", root / "operating" / "numbers_check.py"])
    called = _api_literals(numbers_src)
    tiles = set(re.findall(r"[\"']([A-Za-z0-9_]+)[\"']", numbers_src))   # tile ids the number check reads
    test_src = _literals(list((root / "operator_api" / "tests").glob("test_*.py")))
    for f in feats:
        cov = []
        if f["kind"] == "endpoint":
            if f["method"] == "GET" and any(_template_rx(f["path"].removeprefix("/api/")).match(x) for x in called):
                cov.append("numbers")
            if f["path"].rstrip("/") == "/api/ask":
                cov.append("ask_bank")
            if f["path"].split("{", 1)[0] in test_src:
                cov.append("tests")
            f["in_openapi"] = f["id"] in spec
        elif f["kind"] == "insight" and f["id"] in tiles:
            cov.append("numbers")
        elif f["kind"] == "page" and f["id"] == "/ask":
            cov.append("ask_bank")
        f["coverage"] = cov
    return {"features": feats, "openapi_extra": sorted(spec - {f["id"] for f in feats if f["kind"] == "endpoint"}),
            "numbers_tiles": sorted(tiles)}


# ---- the walk's job and what it saw -----------------------------------------------------------

def walk_job(census: Mapping[str, Any]) -> dict[str, Any]:
    """Pages to open (every static page; each dynamic route through the first link a page shows),
    the API's published GET endpoints without parameters to read directly (a route left out of
    openapi.json, such as a sign-in callback, is not read), and every Insights tile: the built-in
    ones and every tile the served list names (``expand``)."""
    feats = census["features"]
    pg = [f for f in feats if f["kind"] == "page" and not f["id"].startswith("/signin")]
    gets = [{"id": f["id"], "path": f["path"]} for f in feats if f["kind"] == "endpoint" and f["method"] == "GET"
            and not f["params"] and f.get("in_openapi") and not _streams(f)]
    gets += [{"id": f"insight:{f['id']}", "path": f"/api/insights/{f['id']}"} for f in feats if f["kind"] == "insight"]
    return {"pages": [{"id": f["id"], "path": f["id"]} for f in pg if not f["dynamic"]],
            "dynamic": [{"id": f["id"], "pattern": f["pattern"]} for f in pg if f["dynamic"]], "gets": gets,
            "expand": [{"list": "/api/insights", "keys": ["items", "hidden"], "item": "/api/insights/{id}",
                        "prefix": "insight:"}]}


def _streams(f: Mapping[str, Any]) -> bool:
    """Event streams and sign-in plumbing are not reads a walk can finish."""
    p = f["path"]
    return any(w in p for w in ("events", "stream", "/auth/", "logout", "download", "export", "callback"))


def merge(census: Mapping[str, Any], walk: Mapping[str, Any]) -> dict[str, Any]:
    """Each feature with what the walk saw: a page's load, failures, raw leaks, controls; an
    endpoint's status from pages' calls and direct reads; a tile's read."""
    feats = [dict(f) for f in census["features"]]
    by_page = {p.get("id"): p for p in walk.get("pages", ())}
    gets = {g["id"]: g for g in walk.get("gets", ())}
    called: dict[str, list[str]] = {}
    failed_calls: dict[str, list[str]] = {}
    for p in walk.get("pages", ()):
        for c in p.get("calls") or ():
            called.setdefault(c, []).append(p.get("id"))
        for c in p.get("failed") or ():
            m, path, status = c.split(" ")
            failed_calls.setdefault(f"{m} {path}", []).append(status)
    rx = [(f, _template_rx(f["path"])) for f in feats if f["kind"] == "endpoint"]
    hits: dict[str, dict[str, list]] = {}
    for call, who in called.items():
        m, path = call.split(" ", 1)
        for f, r in rx:
            if f["method"] == m and r.match(path):
                h = hits.setdefault(f["id"], {"pages": [], "failed": []})
                h["pages"] += who
                h["failed"] += failed_calls.get(call, [])
                break
    checked = [r for f, r in rx if "numbers" in f["coverage"] and f["method"] == "GET"]
    # the shell's reads (made by every page walked: the sidebar, /api/me) are not a page's own
    walked_calls = [set(p.get("calls") or ()) for p in walk.get("pages", ()) if p.get("calls")]
    shell = set.intersection(*walked_calls) if len(walked_calls) >= 3 else set()
    for f in feats:
        if f["kind"] == "page":
            w = by_page.get(f["id"])
            # a page whose own reads include one the number check reads shows checked numbers
            if w and any(c.startswith("GET ") and c not in shell and any(r.match(c[4:]) for r in checked)
                         for c in w.get("calls") or ()):
                f["coverage"] = [*f["coverage"], "numbers"]
            if w is None:
                f["walk"] = {"status": "not_walked"}
            elif w.get("unreached"):
                f["walk"] = {"status": "unreached", "problem": w.get("problem")}
            else:
                lk = core.leaks(w.get("text") or "")
                bad = bool(w.get("problem") or w.get("failed") or [e for e in w.get("errors") or () if "Content Security Policy" not in e])
                f["walk"] = {"status": "failed" if bad else "ok", "seconds": w.get("seconds"), "settled": w.get("settled"),
                             "problem": w.get("problem"), "failed": w.get("failed"), "slow": w.get("slow"),
                             "errors": [e for e in w.get("errors") or () if "Content Security Policy" not in e][:10],
                             "leaks": lk, "text_chars": len(w.get("text") or ""), "controls": w.get("controls"),
                             "url": w.get("url"), "path": w.get("path"), "shot": w.get("shot")}
                if not bad:
                    f["coverage"] = [*f["coverage"], "walk"]
        elif f["kind"] == "endpoint":
            h = hits.get(f["id"])
            g = gets.get(f["id"])
            f["walk"] = {"called_by": sorted(set(h["pages"]))[:12] if h else [], "failed": h["failed"] if h else [],
                         "get": {k: g.get(k) for k in ("status", "seconds", "bytes")} if g else None}
            ok_get = g is not None and g.get("status") == 200
            ok_call = h is not None and not h["failed"]
            if ok_get or ok_call:
                f["coverage"] = [*f["coverage"], "walk"]
            # a direct read answered 400/422 asks for parameters it was not given: not a failure
            needs_params = g is not None and g.get("status") in (400, 422)
            f["walk"]["status"] = "ok" if (ok_get or ok_call) and not (h and h["failed"]) else \
                ("failed" if (g and g.get("status") != 200 and not needs_params) or (h and h["failed"]) else
                 "needs_params" if needs_params else "not_walked")
        elif f["kind"] == "insight":
            g = gets.get(f"insight:{f['id']}")
            f["walk"] = {"status": "not_walked"} if g is None else {
                "status": "ok" if g.get("status") == 200 else "failed", "http": g.get("status"), "seconds": g.get("seconds"), "bytes": g.get("bytes")}
            if g is not None and g.get("status") == 200:
                f["coverage"] = [*f["coverage"], "walk"]
        elif f["kind"] == "home_module":
            f["walk"] = {"status": "see page /"}
    served_only = sorted(k.removeprefix("insight:") for k in gets if k.startswith("insight:")
                         and k.removeprefix("insight:") not in {f["id"] for f in feats if f["kind"] == "insight"})
    for i in served_only:
        g = gets[f"insight:{i}"]
        feats.append({"kind": "insight", "id": i, "title": "", "claims": "(served measure tile)",
                      "coverage": (["numbers"] if i in set(census.get("numbers_tiles") or ()) else [])
                      + (["walk"] if g.get("status") == 200 else []),
                      "walk": {"status": "ok" if g.get("status") == 200 else "failed",
                               "http": g.get("status"), "seconds": g.get("seconds"), "bytes": g.get("bytes")}})
    return {"features": feats, "openapi_extra": census.get("openapi_extra", [])}


def blind_spots(merged: Mapping[str, Any]) -> dict[str, Any]:
    feats = merged["features"]
    truth = [f for f in feats if f["kind"] in ("page", "endpoint", "insight", "home_module")
             and not {"numbers", "ask_bank"} & set(f["coverage"])]
    broken = [f for f in feats if (f.get("walk") or {}).get("status") == "failed"]
    leaky = [f for f in feats if f["kind"] == "page" and (f.get("walk") or {}).get("leaks")]
    slow = [f for f in feats if f["kind"] == "page" and ((f.get("walk") or {}).get("seconds") or 0) > 5]
    unreached = [f for f in feats if (f.get("walk") or {}).get("status") in ("unreached", "not_walked")
                 and f["kind"] in ("page", "insight")]
    by_kind: dict[str, dict[str, int]] = {}
    for f in feats:
        b = by_kind.setdefault(f["kind"], {"total": 0, "truth_checked": 0, "walked_ok": 0, "failed": 0})
        b["total"] += 1
        b["truth_checked"] += bool({"numbers", "ask_bank"} & set(f["coverage"]))
        b["walked_ok"] += "walk" in f["coverage"]
        b["failed"] += (f.get("walk") or {}).get("status") == "failed"
    return {"by_kind": by_kind, "no_truth_check": [f["id"] for f in truth], "broken": [
        {"id": f["id"], "kind": f["kind"], "walk": f["walk"]} for f in broken],
        "leaks": [{"id": f["id"], "leaks": f["walk"]["leaks"]} for f in leaky],
        "slow_pages": [{"id": f["id"], "seconds": f["walk"]["seconds"], "slow": (f["walk"].get("slow") or [])[:5]} for f in slow],
        "unreached": [f["id"] for f in unreached],
        "endpoints_not_in_openapi": [f["id"] for f in feats if f["kind"] == "endpoint" and not f.get("in_openapi")],
        "openapi_without_code": merged.get("openapi_extra", [])}
