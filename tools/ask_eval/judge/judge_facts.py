#!/usr/bin/env python3
"""judge_facts.py JROOT SET_NAME SET_DIR OUT_JSON : grade answers by facts read from the database, no model.

Each item of SET_DIR/facts.json names facts; each fact's SQL returns the values an answer may give (column
``accept``: one row per accepted reading, e.g. revenue with or without the reversal credit notes), run once at
grading time on the Spark's standby as plx_eval (``judge_v2.run_sql``, read-only, New York time).

* ``number``: some number written in the answer equals an accepted value to the precision it is written in
  (784,783.24 to the cent; 785K to the thousand), or within ``tol`` (relative) where the fact sets one
  (thousands separators, a currency sign, ``k``/``M`` and a leading minus are read; percentages are not numbers
  here);
* ``text``: an accepted value appears in the answer (case and punctuation ignored); ``all``: every row's does;
* ``date``: an accepted date appears in a common written form (2026-08-28, 28 Aug, Aug 28, August 28).

An item passes when every fact passes. A fact whose SQL fails or returns no value is ``unknown`` (said, never a
pass or a fail), and its item is not scored; so is an item SET_DIR/facts.json lists in ``unscored``
(its truth is not decidable from the views the judge reads), said with why. What each item leaves unchecked is SET_DIR/facts.json's
``unchecked``, printed with the score. Answers: JROOT/runs/r<k>/<id>.json (the bench's held answers)."""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_NUM = re.compile(r"(?<![\w.])([-−–]?)\s?(?:[A-Z]{0,3}\$|€|£)?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?![\d,]*\d)(?!\.\d)(\s?[kKmM]\b)?(?!\s?%)")


def numbers(text: str) -> list[tuple[Decimal, Decimal]]:
    """Every number written in ``text`` (``1,234.50``, ``$2.5M``, ``-39,423.79``, ``784K``) as (value, the
    unit of its last written digit: 0.01 for ``1,234.50``, 10000 for ``1.40M``)."""
    out = []
    for sign, whole, frac, scale in _NUM.findall(text or ""):
        try:
            value = Decimal(whole.replace(",", "") + (frac or ""))
        except InvalidOperation:
            continue
        mult = {"k": 1000, "m": 1000000}.get((scale or "").strip().lower(), 1)
        unit = Decimal(1).scaleb(-(len(frac) - 1)) if frac else Decimal(1)
        value, unit = value * mult, unit * mult
        out.append((-value if sign else value, unit))
        if sign:
            out.append((value, unit))   # "-39,423.79": a credit said as a negative or an amount after a dash
    return out


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^0-9a-z]+", " ", (text or "").lower()).split())


def date_forms(day: dt.date) -> list[str]:
    mon, month = day.strftime("%b").lower(), day.strftime("%B").lower()
    return [day.isoformat(), f"{day.day} {mon}", f"{mon} {day.day}", f"{day.day} {month}", f"{month} {day.day}",
            day.strftime("%Y%m%d")]


def check(fact: dict, accepted: list, text: str) -> tuple[bool, str]:
    """(passed, what matched or why not) for one fact against the answer's whole text."""
    kind = fact.get("kind", "number")
    if kind == "number":
        # the value as written: equal to the accepted one rounded where the writer stopped (784,783.24 to
        # the cent, "785K" to the thousand); ``tol`` (relative), only where the fact says readings differ
        tol = Decimal(str(fact.get("tol", 0)))
        got = numbers(text)
        for a in accepted:
            want = Decimal(str(a))
            for n, unit in got:
                room = abs(want) * tol if tol else unit / 2
                if abs(n - want) <= room:
                    return True, f"{n} ~ {want}"
        return False, "no number equal to " + ", ".join(str(a) for a in accepted)
    hay = _norm(text)
    if kind == "date":
        lowered = (text or "").lower()
        for a in accepted:
            day = dt.date.fromisoformat(str(a)[:10])
            for form in date_forms(day):
                if form in lowered or _norm(form) in hay:
                    return True, form
        return False, "no form of " + ", ".join(str(a) for a in accepted)
    # a code reads the same with or without its punctuation (PO#5742, PO 5742, PO5742)
    tight = hay.replace(" ", "")
    found = [a for a in accepted if _norm(str(a))
             and (_norm(str(a)) in hay or _norm(str(a)).replace(" ", "") in tight)]
    if fact.get("all"):
        missing = [a for a in accepted if a not in found]
        return (not missing), ("all named" if not missing else "missing " + ", ".join(map(str, missing)))
    return bool(found), (f"named {found[0]}" if found else "none of " + ", ".join(map(str, accepted)))


def answer_text(path: str) -> tuple[str, str]:
    """(everything the person was shown as text, error) for the last turn of one held answer."""
    held = json.load(open(path))
    turn = (held.get("turns") or [held])[-1]
    parts = [turn.get("text") or "", turn.get("direct_answer") or ""]
    for key in ("blocks", "facts", "extras"):
        if turn.get(key):
            parts.append(json.dumps(turn[key], ensure_ascii=False))
    return "\n".join(parts), str(turn.get("error") or "")


def main(jroot: str, set_name: str, set_dir: str, out: str) -> int:
    import judge_v2 as j
    spec = json.load(open(os.path.join(set_dir, "facts.json")))
    truth: dict = {}
    unscored = spec.get("unscored") or {}
    for iid, facts in spec["facts"].items():
        if iid in unscored:
            continue
        for n, fact in enumerate(facts):
            rows, err = j.run_sql(fact["sql"])
            vals = [] if err else [r.get("accept") for r in json.loads(rows) if r.get("accept") is not None]
            truth[(iid, n)] = (vals, err)
    runs = sorted(glob.glob(os.path.join(jroot, "runs", "r*")))
    result = {"set": set_name, "graded_at": dt.datetime.now(dt.timezone.utc).isoformat(), "runs": {}}
    for run in runs:
        items = {}
        for iid, facts in spec["facts"].items():
            path = os.path.join(run, f"{iid}.json")
            if not os.path.exists(path):
                continue
            text, error = answer_text(path)
            if iid in unscored:
                items[iid] = {"state": "unknown", "error": error or None, "facts": [
                    {"fact": "not scored", "state": "unknown", "why": unscored[iid]}]}
                continue
            graded = []
            for n, fact in enumerate(facts):
                vals, err = truth[(iid, n)]
                if err or not vals:
                    graded.append({"fact": fact["name"], "state": "unknown", "why": err or "the SQL returned no value"})
                    continue
                ok, why = check(fact, vals, text)
                graded.append({"fact": fact["name"], "state": "pass" if ok else "fail", "why": why,
                               "accepted": [str(v) for v in vals]})
            states = {g["state"] for g in graded}
            items[iid] = {"state": "unknown" if "unknown" in states else ("pass" if states == {"pass"} else "fail"),
                          "error": error or None, "facts": graded}
        result["runs"][os.path.basename(run)] = items
    json.dump(result, open(out, "w"), indent=1)
    lines = []
    for run, items in result["runs"].items():
        scored = [i for i in items.values() if i["state"] != "unknown"]
        ok = sum(i["state"] == "pass" for i in scored)
        facts = [f for i in items.values() for f in i["facts"] if f["state"] != "unknown"]
        lines.append(f"{run}: {ok} of {len(scored)} items right ({sum(f['state'] == 'pass' for f in facts)} of "
                     f"{len(facts)} facts); {len(items) - len(scored)} not scored (below, with why)")
        for iid, item in sorted(items.items()):
            bad = [f"{f['fact']}: {f['why']}" for f in item["facts"] if f["state"] != "pass"]
            lines.append(f"  {iid} {item['state']}" + (f" ({item['error']})" if item["error"] else "")
                         + ("" if not bad else " - " + "; ".join(bad)))
    lines.append("Not checked (per item): " + "; ".join(f"{k}: {v}" for k, v in sorted(spec.get("unchecked", {}).items())))
    lines.append("Not checked (all items): prose, sources and links, speed and cost (cost_time.py reports those).")
    open(os.path.join(os.path.dirname(out), "score.txt"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:5]))
