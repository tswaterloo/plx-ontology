"""The quality watch's Ask check: who asks what (roles), which questions run tonight, how an
answer is graded beyond its facts (its sources open), what the page text must not show, and
when a score is a regression.

Nothing here names a record or a value: questions and truths come from the bank
(``evals.qbank``), whose families read real records with their own SQL.
"""

from __future__ import annotations

import collections
import datetime as dt
import hashlib
import math
import re
from typing import Any, Iterable, Mapping, Sequence

from evals.qbank.grade import grade as grade_facts

# Who asks a system's questions in the pilot (12-02). One
# definition: the census and the reports read it from here.
ROLES = ("ceo", "purchasing", "qc", "scheduling", "customer_service", "finance")
ROLE_BY_SYSTEM = {
    "sales": "customer_service", "shipping": "customer_service",
    "ar": "finance", "ap": "finance", "finance": "finance",
    "purchasing": "purchasing", "stock": "purchasing", "master": "purchasing",
    "quality": "qc", "documents": "qc", "sharepoint_lists": "qc",
    "production": "scheduling", "planner": "scheduling",
    "mission_control": "ceo", "meetings": "ceo", "mail": "ceo", "teams": "ceo", "org": "ceo",
    "cross": "ceo",
}
# the CEO asks the totals, rankings and comparisons of every system
CEO_KINDS = {"sum", "rank", "compare"}


def role_of(item: Mapping[str, Any]) -> str:
    """The item's asking role: its own when the family names one, the CEO for totals, rankings
    and comparisons, else its system's; ``unknown`` for a system nobody asks for (said in the
    report, never folded into another role)."""
    if item.get("role") in ROLES:
        return str(item["role"])
    if item.get("kind") in CEO_KINDS:
        return "ceo"
    return ROLE_BY_SYSTEM.get(str(item.get("system")), "unknown")


def _rank(key: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}/{key}".encode()).hexdigest()


def rotating_sample(items: Sequence[Mapping[str, Any]], n: int, night: int,
                    salt: str = "quality-watch") -> list[Mapping[str, Any]]:
    """Tonight's ``n`` items: each role's items in one fixed shuffled order, and each night
    takes the next window of every role's order (wrapping), the roles sharing ``n`` evenly (a
    role with fewer items gives its spare places to the others). Over enough nights every item
    of the bank is asked; no item is asked twice before its role's whole list was."""
    by: dict[str, list[Mapping[str, Any]]] = collections.defaultdict(list)
    for it in items:
        by[role_of(it)].append(it)
    for v in by.values():
        v.sort(key=lambda i: _rank(str(i["id"]), salt))
    roles = sorted(by)
    if not roles or n <= 0:
        return []
    quota = {r: 0 for r in roles}
    left = min(n, sum(len(v) for v in by.values()))
    while left:
        open_roles = [r for r in roles if quota[r] < len(by[r])]
        for r in open_roles:
            if left:
                quota[r] += 1
                left -= 1
    out: list[Mapping[str, Any]] = []
    for r in roles:
        k, pool = quota[r], by[r]
        if not k:
            continue
        start = (night * k) % len(pool)
        out += [pool[(start + i) % len(pool)] for i in range(k)]
    return out


# The benchmark asks the hard questions pilot people ask: cross-system families, multi-step
# and follow-up chains, and questions mined from real use (owner 12-02: 40-60 high-impact
# items, about 15 a night plus 5 fixed regression items; never hundreds).
HARD_KINDS = {"multi", "followup", "mined"}


def is_hard(item: Mapping[str, Any]) -> bool:
    return str(item.get("family", "")).startswith("x_") or item.get("kind") in HARD_KINDS


def hard_pool(items: Sequence[Mapping[str, Any]], size: int, salt: str = "quality-watch-pool"
              ) -> list[Mapping[str, Any]]:
    """The fixed benchmark: ``size`` hard items taken in turn from each family (a mined
    question's family is its role: real use spread over the roles), each family's items in one
    fixed hashed order. The same bank gives the same pool; items are never rewritten."""
    groups: dict[str, list[Mapping[str, Any]]] = collections.defaultdict(list)
    for it in items:
        if is_hard(it):
            key = f"mined:{role_of(it)}" if it.get("source") == "mined" else str(it.get("family"))
            groups[key].append(it)
    for v in groups.values():
        v.sort(key=lambda i: _rank(str(i["id"]), salt))
    order = sorted(groups, key=lambda k: _rank(k, salt))
    out: list[Mapping[str, Any]] = []
    while len(out) < size and any(groups[k] for k in order):
        for k in order:
            if groups[k] and len(out) < size:
                out.append(groups[k].pop(0))
    return out


def fixed_slice(items: Sequence[Mapping[str, Any]], k: int, salt: str = "quality-watch-holdout"
                ) -> list[Mapping[str, Any]]:
    """The same ``k`` items every night (by a hash of the id): the held-out trend line."""
    return sorted(items, key=lambda i: _rank(str(i["id"]), salt))[:k]


def night_number(day: dt.date) -> int:
    return (day - dt.date(2026, 1, 1)).days


# ---- grading -----------------------------------------------------------------------------

def sources_verdict(ask: Mapping[str, Any]) -> dict[str, Any]:
    """Whether the answer's cited sources open for the reader: every source the walk found in
    the answer (an object with a handle and open_url) is opened through GET /api/source. A
    source with no open_url, or whose read is not 200, does not open. An answer that states
    company facts with no source at all has ``cited`` false."""
    srcs = list(ask.get("sources") or ())
    no_link = [s["handle"] for s in srcs if not s.get("open_url")]
    broken = [f"{s['handle']} ({s.get('status')})" for s in srcs if s.get("status") != 200]
    return {"n": len(srcs), "opened": sum(s.get("status") == 200 for s in srcs),
            "no_link": no_link, "broken": broken, "cited": bool(srcs),
            "ok": bool(srcs) and not broken and not no_link}


def grade_ask(item: Mapping[str, Any], ask: Mapping[str, Any] | None) -> dict[str, Any]:
    """One item's row: ``correct`` (the bank's grader: numbers, names, dates against the SQL
    truth), ``sources`` (above), ``ok`` = both. A question whose truth is that nothing can be
    found needs no source. No ask record (the walk never got to it) is ``unanswered``, never a
    pass."""
    if ask is None or ask.get("aborted"):   # never asked, or the walk was stopped mid-question
        return {"id": item["id"], "answered": False, "ok": False, "correct": False,
                "why": ["not asked"], "role": role_of(item), "system": item.get("system"),
                "kind": item.get("kind"), "family": item.get("family")}
    if item.get("stale"):   # its truth no longer grades (said why), so the answer is not scored
        src = sources_verdict(ask)
        return {"id": item["id"], "answered": True, "scored": False, "ok": False, "correct": False,
                "why": ["not scored: " + str(item.get("stale_reason") or "truth does not grade")],
                "sources": src, "seconds": ask.get("seconds"), "error": ask.get("error"),
                "outcome": (ask.get("answer") or {}).get("outcome"), "role": role_of(item), "system": item.get("system"),
                "kind": item.get("kind"), "family": item.get("family"), "variant": item.get("variant")}
    ans = dict(ask.get("answer") or {})
    if ans:
        ans["text"] = ans.get("direct_answer") or ""
    ans["error"] = ask.get("error")
    correct, why = grade_facts(item, ans if ask.get("answer") or ask.get("error") else None)
    src = sources_verdict(ask)
    needs_source = not (item.get("grading") or {}).get("cannot")
    ok = correct and (src["ok"] or not needs_source)
    if correct and needs_source and not src["ok"]:
        why = list(why) + ["sources: " + ("none cited" if not src["cited"] else
                                          f"{len(src['broken'])} do not open, {len(src['no_link'])} have no link")]
    return {"id": item["id"], "answered": True, "ok": ok, "correct": correct, "why": why,
            "sources": src, "seconds": ask.get("seconds"), "error": ask.get("error"),
            "outcome": ans.get("outcome"), "role": role_of(item), "system": item.get("system"),
            "kind": item.get("kind"), "family": item.get("family"), "variant": item.get("variant")}


def _pct(k: int, n: int) -> float | None:
    return round(100.0 * k / n, 1) if n else None


def summarize(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pass rates overall and per role, system and family; answered and unanswered counted
    apart (an item not asked is never in a rate's denominator silently: ``unanswered``), and an
    answered item whose truth no longer grades apart too (``unscored`` with its reasons)."""
    unscored = [r for r in rows if r["answered"] and r.get("scored") is False]
    done = [r for r in rows if r["answered"] and r.get("scored") is not False]

    def block(rs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        src = [r for r in rs if r.get("sources", {}).get("n")]
        return {"n": len(rs), "ok": sum(r["ok"] for r in rs), "pct": _pct(sum(r["ok"] for r in rs), len(rs)),
                "correct_pct": _pct(sum(r["correct"] for r in rs), len(rs)),
                "sources_open_pct": _pct(sum(r["sources"]["opened"] for r in src),
                                         sum(r["sources"]["n"] for r in src)),
                "uncited": sum(1 for r in rs if r.get("sources") and not r["sources"]["cited"]),
                "errors": sum(1 for r in rs if r.get("error"))}

    def by(key: str) -> dict[str, Any]:
        groups: dict[str, list] = collections.defaultdict(list)
        for r in done:
            groups[str(r.get(key))].append(r)
        return {k: block(v) for k, v in sorted(groups.items())}

    secs = sorted(r["seconds"] for r in done if isinstance(r.get("seconds"), (int, float)))
    return {"sampled": len(rows), "answered": len(done) + len(unscored), "unanswered": len(rows) - len(done) - len(unscored),
            "unscored": len(unscored), "unscored_why": dict(collections.Counter(r["why"][0].split(" (")[0] for r in unscored)),
            **block(done), "seconds_p50": secs[len(secs) // 2] if secs else None,
            "seconds_p90": secs[min(len(secs) - 1, int(0.9 * len(secs)))] if secs else None,
            "by_role": by("role"), "by_system": by("system"), "by_family": by("family"),
            "misses": dict(collections.Counter(
                str(w).split(" (")[0].split(":")[0] for r in done if not r["ok"] for w in r["why"][:1]).most_common())}


# ---- regressions ---------------------------------------------------------------------------

def _drop_limit(p: float, n: int, floor: float) -> float:
    """A drop counts when it is beyond two standard errors of a difference of two nights' rates
    at this size, and never below ``floor`` points."""
    q = max(min(p / 100.0, 0.99), 0.01)
    return max(floor, 100.0 * 2 * math.sqrt(2 * q * (1 - q) / max(n, 1)))


def regressions(history: Sequence[Mapping[str, Any]], tonight: Mapping[str, Any], *,
                metrics: Iterable[tuple[str, int]], nights: int = 7, floor: float = 8.0
                ) -> list[dict[str, Any]]:
    """Each metric (a dotted path into a night's record, with the least sample it needs) that
    fell below the mean of the last ``nights`` nights by more than the drop limit. A metric
    tonight could not measure is not a regression but is said: ``unmeasured``."""
    out = []
    for path, min_n in metrics:
        now, n = _get(tonight, path)
        if now is None:
            out.append({"metric": path, "unmeasured": True})
            continue
        window = history[-nights:]
        if path == "holdout.pct":
            # Preserve the history window and all other metrics. Older rows
            # without a cohort cannot prove which questions and keys were used.
            current = tonight["holdout"]
            comparable = []
            changes = {"same_questions_changed_grading": 0, "changed_questions": 0}
            for h in window:
                old = h.get("holdout") or {}
                if (current.get("cohort") and old.get("cohort") and old.get("pct") is not None
                        and old.get("requested") == old.get("sampled") == old.get("answered")
                        == old.get("n") == old.get("attempted") == n and old.get("errors") == 0
                        and old.get("missing") == old.get("aborted") == 0):
                    if old["cohort"] == current["cohort"]:
                        comparable.append(h)
                    elif old.get("question_set") and current.get("question_set"):
                        changes["same_questions_changed_grading" if old["question_set"] == current["question_set"]
                                else "changed_questions"] += 1
            window = comparable
            if n is None or n < min_n or not any(_get(h, path)[0] is not None for h in window):
                out.append({"metric": path, "unmeasured": True, "why": "no comparable holdout baseline",
                            **changes})
                continue
        if n is not None and n < min_n:
            continue
        past = [v for v, _n in (_get(h, path) for h in window) if v is not None]
        if not past:
            continue
        base = sum(past) / len(past)
        limit = _drop_limit(base, n or min_n, floor)
        if base - now > limit:
            out.append({"metric": path, "tonight": now, "baseline": round(base, 1), "nights": len(past),
                        "limit": round(limit, 1), "n": n})
    return out


# Ask speed (owner 12-02: speed must not drift unnoticed): a median over this many seconds is
# a breach of the quality watch, for tonight's watched questions and for real people's asks of
# the last day (the work log; the canary is never logged there, a walk's event is marked)
ASK_MEDIAN_LIMIT_S = 30.0


def median(values: Sequence[float]) -> float | None:
    xs = sorted(values)
    if not xs:
        return None
    mid = len(xs) // 2
    return float(xs[mid]) if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2.0


def speed_breaches(tonight: Mapping[str, Any], limit: float = ASK_MEDIAN_LIMIT_S
                   ) -> list[dict[str, Any]]:
    """The speed lines of ``tonight``'s record (``speed``: each median with its sample): one
    breach per median over ``limit`` seconds; a median that could not be read is said
    ``unmeasured`` with why, never taken as fast."""
    out = []
    for key, got in (tonight.get("speed") or {}).items():
        if not isinstance(got, Mapping):
            continue
        if got.get("median_s") is None:
            out.append({"metric": f"speed.{key}", "unmeasured": True, "why": got.get("why")})
        elif got["median_s"] > limit:
            out.append({"metric": f"speed.{key}", "tonight": round(got["median_s"], 1),
                        "over": limit, "n": got.get("n")})
    return out


def _get(rec: Mapping[str, Any], path: str) -> tuple[float | None, int | None]:
    """(value, its sample size) at a dotted path whose leaf is ``<block>.<field>``: the block's
    ``n`` is the sample size."""
    cur: Any = rec
    parts = path.split(".")
    for p in parts[:-1]:
        cur = cur.get(p) if isinstance(cur, Mapping) else None
    if not isinstance(cur, Mapping):
        return None, None
    v = cur.get(parts[-1])
    return (float(v) if isinstance(v, (int, float)) else None), cur.get("n")


# ---- what a screen must not show -----------------------------------------------------------

LEAKS = {
    "guid": re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
    "handle": re.compile(r"\b(?:bc|api|graph-mail|graph-teams|sharepoint|sage|mc|fm|portal)://\S+", re.I),
    "internal_id": re.compile(r"\b(?:apg|fm-po|fm-so|porhseq|oeordh)[_-]\w+", re.I),
    "json": re.compile(r"[{\[]\s*\"[A-Za-z_]+\"\s*:"),
    "placeholder": re.compile(r"\b(?:undefined|NaN|null)\b|\[object Object\]"),
    "iso_stamp": re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"),
    "python_repr": re.compile(r"\b(?:Decimal\('|datetime\.(?:date|datetime)\()"),
}


def leaks(text: str) -> dict[str, list[str]]:
    """Raw values a person should never be shown, by kind, each with up to the first 3
    examples (the count is whole)."""
    out = {}
    for kind, rx in LEAKS.items():
        found = [m.group(0)[:80] for m in rx.finditer(text or "")]
        if found:
            out[kind] = {"count": len(found), "examples": list(dict.fromkeys(found))[:3]}
    return out
