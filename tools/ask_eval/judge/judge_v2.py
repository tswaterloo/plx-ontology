"""judge_v2.py ROOT SET SETDIR OUT : one judge for both Ask benchmarks (HARD20, Private-45).

What changed from judge_key.py / judge_held.py (12-04 audit):
  1. LIVE KEY. Every item's key SQL runs as of the answer's time (HARD20 already did; Private-45 read a
     file frozen on 11-21). Relative windows in Private-45 truth SQL are placeholders ({D:..}/{U:..})
     resolved from ANSWERED_AT, so "yesterday" is never graded against a hard-coded November day.
  2. RE-KEY. Once per item per judge run, the original key text (written weeks ago, full of literals)
     is rewritten into discrete requirements that are true as of ANSWERED_AT (rekey.txt). Cached by
     (original key, live rows), so the checklist only changes when the data does.
  3. MECHANICAL PASS. The rubric call returns one verdict per requirement, plus form limits and
     data-gap handling; pass = every MUST met, no MUST NOT violated, no FORM violated, no guess over
     missing data, and no wrong fact (the fact check against the database is unchanged from v1).
     The old holistic 0-3 is still recorded ("score", capped at 1 by a wrong fact) for continuity.
  4. MANY RUNS. ROOT/runs/<run>/<id>.json: any number of runs of the same set are judged in one call
     against the same re-keyed checklist; results are keyed "<run>/<id>".
Fails closed like v1: no read-only database -> exit 3; a planted wrong figure not caught -> exit 4.
EVAL_PSQL_MODE=box runs SQL through `sudo -u postgres psql` + `set role plx_eval` (key checks on the
box); default is the Spark relay (every login is plx_eval, read-only)."""
import concurrent.futures as cf
import datetime as dt
import glob
import hashlib
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ET, UTC = ZoneInfo("America/New_York"), dt.timezone.utc
MODEL = os.environ.get("JUDGE_MODEL", "claude-sonnet-5-5")
REKEY_MODEL = os.environ.get("CHECKLIST_MODEL", "claude-opus-5-5")
MODE = os.environ.get("EVAL_PSQL_MODE", "spark")
KEY_TIMEOUT_S = int(os.environ.get("SQL_TIMEOUT_S", "180"))
ROWS_CHARS, KEY_BLOCK_CHARS, EVIDENCE_CHARS = 8_000, 24_000, 150_000
ANSWER_CHARS, TURN_CHARS = 24_000, 8_000
FILE_CHARS = 20_000   # per produced file shown to the grader
CAP_WRONG = 1
GRADINGS = 1 if os.environ.get("GRADINGS") == "1" else 2
PG_ENV = {"PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=60s", "PGDATABASE": "plx",
          "PSQLRC": "/dev/null", "PAGER": "cat", "PSQL_PAGER": "cat"}
PLACE = re.compile(r"\{(D|U):([a-z_]+)([+-]\d+)?\}")


def now_et(ts=None):
    """A time (default now) as New York 'YYYY-MM-DD HH:MM', whatever the host's own zone is."""
    return (dt.datetime.fromtimestamp(ts, ET) if ts else dt.datetime.now(ET)).strftime("%Y-%m-%d %H:%M")


def read(name):
    return open(os.path.join(HERE, name)).read()


# ------------------------------------------------------------------ time placeholders
def _when(name, off, now):
    """A date (or, for `now`, a datetime) relative to the answer's time in America/New_York."""
    d = now.date()
    if name == "now":
        return now + dt.timedelta(days=off)
    base = {"today": d, "week": d - dt.timedelta(days=d.weekday()), "month": d.replace(day=1),
            "pmonth": (d.replace(day=1) - dt.timedelta(days=1)).replace(day=1),
            "pmonth_end": d.replace(day=1) - dt.timedelta(days=1), "year": d.replace(month=1, day=1)}
    if name not in base:
        raise ValueError(f"unknown time placeholder {name}")
    return base[name] + dt.timedelta(days=off)


def render_sql(sql, at):
    """{D:spec} -> 'YYYY-MM-DD' text; {U:spec} -> that day's New York midnight (or `now`) as UTC
    'YYYY-MM-DDTHH:MM' text; then v1's {T} (the answer's timestamp)."""
    now = dt.datetime.strptime(at[:16], "%Y-%m-%d %H:%M").replace(tzinfo=ET)

    def sub(m):
        v = _when(m.group(2), int(m.group(3) or 0), now)
        if m.group(1) == "D":
            return (v.date() if isinstance(v, dt.datetime) else v).isoformat()
        u = v.astimezone(UTC) if isinstance(v, dt.datetime) else dt.datetime(v.year, v.month, v.day, tzinfo=ET).astimezone(UTC)
        return u.strftime("%Y-%m-%dT%H:%M")
    sql = PLACE.sub(sub, sql)
    return sql.replace("date {T}", f"(timestamp '{at}')::date").replace("{T}", f"timestamp '{at}'")


# ------------------------------------------------------------------ database
def env_clean():
    e = {k: v for k, v in os.environ.items() if not any(s in k for s in ("KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL", "DSN"))}
    e.update(PG_ENV)
    home = os.environ.get("JUDGE_HOME", "/var/lib/plx-workbench")   # the Spark sandbox's Claude login
    if os.path.isfile(os.path.join(home, ".claude", ".credentials.json")):
        e["HOME"] = home
    return e


def run_sql(sql, timeout_s=KEY_TIMEOUT_S):
    """(rows as JSON text, None) or (None, short error). Read-only, as plx_eval, New York time."""
    q = f"select coalesce(json_agg(t)::text, '[]') from ({sql.strip().rstrip(';')}) t"
    try:
        if MODE == "box":
            pre = (f"set default_transaction_read_only=on; set statement_timeout='{timeout_s}s'; "
                   "set timezone='America/New_York'; set role plx_eval;\n")
            r = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-X", "-q", "-At", "-P", "pager=off", "-d", "plx",
                                "-v", "ON_ERROR_STOP=1"], input=pre + q + ";", capture_output=True, text=True, timeout=timeout_s + 30)
        else:
            env = {**env_clean(), "PGTZ": "America/New_York",
                   "PGOPTIONS": f"-c default_transaction_read_only=on -c statement_timeout={timeout_s}s"}
            r = subprocess.run(["psql", "-X", "-At", "-c", q], capture_output=True, text=True, env=env, timeout=timeout_s + 30)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if r.returncode != 0:
        return None, r.stderr.strip()[:200] or "psql failed"
    out = r.stdout.strip()
    return out[out.find("["):] if "[" in out else out, None


def db_ok():
    rows, err = run_sql("select current_user u, current_setting('transaction_read_only') ro, (select count(*) from biz.purchase_orders) > 0 has", 60)
    try:
        v = json.loads(rows)[0]
        return v["u"] == "plx_eval" and v["ro"] == "on" and v["has"] is True, str(rows)
    except Exception:
        return False, str(err or rows)


# ------------------------------------------------------------------ the two sets
class Hard20:
    name = "hard20"
    written = "2026-11-23"

    def __init__(self, d):
        # the set's own key queries (set data under ASK_EVAL_DATA, never a package): loaded by path
        spec = importlib.util.spec_from_file_location("hard20_key_sql", os.path.join(d, "key_sql.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.key = mod.KEY
        self.items = {i["id"]: i for i in json.load(open(os.path.join(d, "items.json")))["items"]}

    def queries(self, iid):
        return list(self.key.get(iid, []))

    def original(self, iid):
        return str(self.items[iid].get("expect") or ""), ""

    def question(self, iid):
        return str(self.items[iid].get("question") or "")

    def answer(self, d):
        """(answered_at, answer text, evidence, charts, files, error, seconds, attached)"""
        charts = [{k: c.get(k) for k in ("kind", "title", "type", "series")} | {"rows": (lambda r: r if isinstance(r, int) else len(r or []))(c.get("rows"))}
                  for c in (d.get("charts") or []) if isinstance(c, dict)]
        files = produced([d])
        calls = (d.get("run") or {}).get("calls") or []
        ev = "\n".join(f"[{n}] {c.get('tool')} {json.dumps(c.get('args'), default=str)[:600]}\n=> {str(c.get('result') or '')}" for n, c in enumerate(calls))
        return d.get("answered_at"), cut(d.get("text") or "", ANSWER_CHARS, "ANSWER"), ev, charts, files, d.get("error"), d.get("total_s")


class Private45:
    name = "private45"

    def __init__(self, d):
        self.dir = d
        self.items = {}
        for line in open(os.path.join(d, "questions.jsonl")):
            r = json.loads(line)
            self.items[r["id"]] = r
        self.written = "2026-11-21"

    def queries(self, iid):
        s = open(os.path.join(self.dir, "truth", iid + ".sql")).read()
        parts = re.split(r"(?m)^-- \[([^\]]+)\]\s*$", s)
        return [(parts[j], "", parts[j + 1]) for j in range(1, len(parts), 2) if parts[j + 1].strip()]

    def original(self, iid):
        it = self.items[iid]
        key = (str(it.get("expected") or "") + "\nMUST: " + it["grading"]["must"] + "\nMUST NOT: " + it["grading"]["must_not"]
               + ("\nNOTE: " + it["as_of_note"] if it.get("as_of_note") else ""))
        try:
            t = json.load(open(os.path.join(self.dir, "truth", iid + ".json")))
            frozen = "FROZEN FACTS as of " + str(t.get("as_of")) + " (ET): " + json.dumps(t.get("facts"), default=str)[:6000]
        except Exception:
            frozen = ""
        return key, frozen

    def question(self, iid):
        return " || ".join(self.items[iid].get("turns") or [])

    def answer(self, d):
        trs = d.get("turns") or []
        convo = "\n".join(f"[turn {t['turn']} ({t.get('total_s')} s){' ERROR ' + str(t['error']) if t.get('error') else ''}] USER: {t['question']}\n"
                          f"ASSISTANT: {cut(t.get('text') or '(empty)', TURN_CHARS, 'TURN')}" for t in trs)
        evs = []
        for t in trs:
            for n, c in enumerate((t.get("run") or {}).get("calls") or []):
                evs.append(f"[t{t['turn']}.{n}] {c.get('tool')} {json.dumps(c.get('args'), default=str)[:400]}\n=> {str(c.get('result') or '')[:6000]}")
        return (trs[0].get("answered_at") if trs else None, cut(convo, ANSWER_CHARS, "ANSWER"), "\n".join(evs), [], produced(trs),
                next((t.get("error") for t in trs if t.get("error")), None), sum(t.get("total_s") or 0 for t in trs))


def produced(holders):
    """The files the answer produced or returned: name and kind, and their text where the run's
    files were read into the answer (bin/files_text.py), else why not."""
    out = []
    for h in holders:
        for f in (h.get("documents") or []) + (h.get("attachments") or []):
            if isinstance(f, dict):
                e = {k: f.get(k) for k in ("name", "kind", "mime", "filename", "title") if f.get(k)}
                if f.get("text") is not None:
                    e["text"] = f["text"]
                elif f.get("text_error"):
                    e["text"] = "(could not be read: " + str(f["text_error"]) + ")"
                out.append(e)
    return out


def files_block(files):
    if not files:
        return "FILES: none\n"
    parts = []
    for i, f in enumerate(files, 1):
        meta = {k: v for k, v in f.items() if k != "text"}
        body = f.get("text")
        parts.append(f"--- FILE {i}: {json.dumps(meta)} ---\n"
                     + (cut(body, FILE_CHARS, "FILE") if body is not None else "(contents not shown)"))
    return ("FILES THE ASSISTANT PRODUCED OR RETURNED (their contents are part of the answer):\n"
            + "\n".join(parts) + "\n")


def cut(s, n, what):
    return s if len(s) <= n else s[:n] + f"\n[{what} CUT: {n:,} of {len(s):,} characters shown]"


# ------------------------------------------------------------------ live key
_key_cache = {}


def key_block(iid, at):
    """The item's key queries run as of `at`; a failed query is said, never dropped.
    Returns (text block, number of failed queries)."""
    if (iid, at) in _key_cache:
        return _key_cache[(iid, at)]
    out, failed = [], 0
    for fid, claim, q in SET.queries(iid):
        try:
            sql = render_sql(q, at)
            rows, err = run_sql(sql)
        except Exception as e:  # noqa: BLE001 - a bad placeholder is a failed query, said
            sql, rows, err = q, None, f"{type(e).__name__}: {e}"
        if err:
            failed += 1
            body = f"QUERY FAILED: {err}"
        else:
            body = cut(rows, ROWS_CHARS, "ROWS")
        out.append(f"- {fid}{': ' + claim if claim else ''}\n  SQL: {' '.join(sql.split())[:3000]}\n  ROWS: {body}")
    _key_cache[(iid, at)] = ("\n".join(out) or "(no key queries for this item)", failed)
    return _key_cache[(iid, at)]


# ------------------------------------------------------------------ model calls
def claude(prompt, model, tools=False, timeout=300):
    from operating.card_text import run_model
    cmd = ["claude", "-p", "--model", model, "--output-format", "json", "--strict-mcp-config", "--no-session-persistence"]
    cmd += (["--tools", "Bash", "--allowedTools", "Bash(psql:*)", "--max-turns", os.environ.get("JUDGE_FACT_TURNS", "12")] if tools else ["--tools", ""])
    try:
        r = run_model(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, env=env_clean(), cwd="/tmp")
        meta = json.loads(r.stdout)
    except Exception as e:  # noqa: BLE001 - an unreadable reply is retried by the caller
        return "", 0.0, 0, f"{type(e).__name__}"
    return meta.get("result") or "", meta.get("total_cost_usd") or 0.0, meta.get("num_turns") or 0, None


def last_json(txt):
    for i in [j for j, ch in enumerate(txt) if ch == "{"][::-1][:200]:
        try:
            v = json.loads(txt[i: txt.rfind("}") + 1])
            if isinstance(v, dict):
                return v
        except Exception:
            pass
    return None


def first_json(txt):
    try:
        v = json.loads(txt[txt.find("{"): txt.rfind("}") + 1])
        return v if isinstance(v, dict) else None
    except Exception:
        return last_json(txt)


# ------------------------------------------------------------------ re-key
def _req_list(v, prefix):
    out = []
    for n, x in enumerate(v or [], 1):
        if isinstance(x, dict) and str(x.get("text") or "").strip():
            out.append({"id": f"{prefix}{n}", "text": str(x["text"]).strip(), "reference": str(x.get("reference") or "").strip()[:2500],
                        "source": x.get("source") or "original", "conditional": bool(x.get("conditional")), "uncheckable": bool(x.get("uncheckable"))})
    return out


def rekey(iid, at):
    """The item's requirements as of `at`: {"must", "must_not", "form", "changes", ...}. Cached on disk
    by the original key and the live rows, so an unchanged database gives the same checklist."""
    orig, frozen = SET.original(iid)
    rows, failed = key_block(iid, at)
    prompt_txt = read("rekey.txt")
    h = hashlib.sha256("\x00".join([prompt_txt, REKEY_MODEL, SET.question(iid), orig, rows, str(at)[:10]]).encode()).hexdigest()[:20]
    path = os.path.join(CACHE, f"{SET.name}-{iid}-{h}.json")
    if os.path.isfile(path):
        try:
            v = json.load(open(path))
            v["cached"] = True
            return v
        except Exception:
            pass
    prompt = (f"{prompt_txt}\n\nANSWERED_AT: {at} (America/New_York)\nQUESTION: {SET.question(iid)}\n"
              f"ORIGINAL KEY (written {SET.written}):\n{orig}\n{frozen}\n"
              f"LIVE KEY ROWS (as of ANSWERED_AT; {failed} query(ies) failed):\n{cut(rows, KEY_BLOCK_CHARS, 'KEY ROWS')}")
    cost, v = 0.0, None
    for attempt in range(3):
        txt, c, _, _ = claude(prompt + ("" if attempt == 0 else "\n\nYOUR LAST REPLY WAS NOT THE JSON OBJECT. Reply with ONLY the JSON object."), REKEY_MODEL, timeout=600)
        cost += c
        got = first_json(txt)
        if isinstance(got, dict) and _req_list(got.get("must"), "M"):
            v = got
            break
    if v is None:   # said, never silent: the original key stands as one requirement and the live rows decide
        out = {"must": [{"id": "M1", "text": orig, "source": "original", "uncheckable": False}], "must_not": [], "form": [],
               "changes": [], "rekey_failed": True}
    else:
        out = {"must": _req_list(v.get("must"), "M"), "must_not": _req_list(v.get("must_not"), "N"), "form": _req_list(v.get("form"), "F"),
               "changes": [str(x)[:400] for x in (v.get("changes") or [])][:40], "rekey_failed": False}
    out.update({"at": at, "failed_queries": failed, "cost_usd": round(cost, 3), "cached": False})
    if not out["rekey_failed"] and not failed:   # a checklist built on a failed query is rebuilt next time
        os.makedirs(CACHE, mode=0o700, exist_ok=True)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(out, f, indent=1)
    return out


def req_block(rk):
    def lines(xs):
        return "\n".join(f"- {x['id']}{' [conditional]' if x.get('conditional') else ''}{' [uncheckable]' if x.get('uncheckable') else ''}: {x['text']}"
                         + (f"\n    reference: {x['reference']}" if x.get("reference") else "") for x in xs) or "- (none)"
    return f"MUST:\n{lines(rk['must'])}\nMUST NOT:\n{lines(rk['must_not'])}\nFORM (limits the question itself sets):\n{lines(rk['form'])}"


# ------------------------------------------------------------------ grading
MUST_OK, NOT_OK, FORM_OK = {"met", "uncheckable"}, {"ok"}, {"met"}


def _verdicts(v, rk):
    """Every requirement's verdict from the rubric reply, or None when an id is missing or malformed."""
    out = {}
    for part, allowed in (("must", {"met", "partial", "missed", "contradicted", "uncheckable"}), ("must_not", {"ok", "violated"}), ("form", {"met", "violated"})):
        got = {str(x.get("id")): x for x in (v.get(part) or []) if isinstance(x, dict)}
        for r in rk[part]:
            x = got.get(r["id"])
            if not x or str(x.get("verdict")) not in allowed:
                return None
            out[r["id"]] = {"verdict": str(x["verdict"]), "note": str(x.get("note") or "")[:300]}
    return out


def grade_once(path):
    d = json.load(open(path))
    iid = os.path.basename(path)[:-5]
    at, text, full_ev, charts, files, error, seconds = SET.answer(d)
    at = at or now_et(os.path.getmtime(path))
    keyb, failed = key_block(iid, at)
    rk = REKEYS[f"{iid}@{str(at)[:10]}"]
    kind = SET.items[iid].get("kind")
    head = (f"KIND: {kind}\nANSWERED_AT: {at} (America/New_York)\nQUESTION: {SET.question(iid)}\nCHARTS: {json.dumps(charts)[:1500]}\n"
            f"{files_block(files)}ERROR: {error}\nSECONDS: {seconds}\n")
    prompt = (f"{RUBRIC}\n\n{head}REQUIREMENTS (the key as of ANSWERED_AT):\n{req_block(rk)}\n"
              f"KEY FACTS (SQL as of the answer's time; the data decides):\n{cut(keyb, KEY_BLOCK_CHARS, 'KEY FACTS')}\nANSWER:\n{text}")
    evidence = cut(full_ev, EVIDENCE_CHARS, "EVIDENCE")
    attached = [os.path.basename(a) for a in SET.items[iid].get("attach") or []]
    fprompt = (f"{FACTS}\n\nANSWERED_AT: {at} (America/New_York)\nGRADED_AT: {now_et()} (America/New_York)\n"
               f"QUESTION: {SET.question(iid)}\nATTACHED FILES (not in the database): {json.dumps(attached)}\nKEY FACTS:\n{keyb}\n"
               f"EVIDENCE:\n{evidence or '(no reads)'}\n\nANSWER:\n{text}")

    def rubric():
        cost, v, verd = 0.0, None, None
        for attempt in range(3):
            txt, c, _, _ = claude(prompt + ("" if attempt == 0 else "\n\nYOUR LAST REPLY WAS NOT THE JSON OBJECT WITH EVERY REQUIREMENT ID. Reply with ONLY that JSON object."), MODEL)
            cost += c
            v = first_json(txt)
            verd = _verdicts(v, rk) if isinstance(v, dict) else None
            if verd is not None:
                return v, verd, cost, attempt
        return (v if isinstance(v, dict) else {}), None, cost, 2

    def facts():
        cost, turns = 0.0, 0
        f, txt = None, ""
        for attempt, wait in enumerate((0, 20, 60)):
            if wait:
                time.sleep(wait)
            txt, c, turns, _ = claude(fprompt + ("" if attempt == 0 else "\n\nFinish with ONLY the JSON object on the last line."), MODEL, tools=True, timeout=900)
            cost += c
            f = last_json(txt)
            unreachable = isinstance(f, dict) and (f.get("db_error") or any(
                re.search(r"too many connections|connection (?:refused|failed)|could not connect|database unreachable", str(x.get("evidence") or ""), re.I)
                for x in f.get("facts") or [] if isinstance(x, dict)))
            if isinstance(f, dict) and isinstance(f.get("facts"), list) and not unreachable:
                return f["facts"], cost, turns, None
        return None, cost, turns, ("database unreachable" if isinstance(f, dict) and f.get("db_error") else "fact check unreadable: " + str(txt)[:200])

    with cf.ThreadPoolExecutor(2) as both:
        rf, ff = both.submit(rubric), both.submit(facts)
        (v, verd, c1, retries), (fl, c2, turns, ferr) = rf.result(), ff.result()

    wrong = [x for x in fl or [] if isinstance(x, dict) and x.get("verdict") == "wrong"]
    res = {"kind": kind, "total_s": seconds, "answered_at": at, "failed_key_queries": failed,
           "holistic": v.get("holistic") if isinstance(v.get("holistic"), int) else None,
           "issues": [str(x)[:300] for x in (v.get("issues") or [])][:20],
           "facts": fl if fl is not None else [ferr], "facts_unreadable": fl is None, "wrong_candidates": wrong,
           "fact_counts": {k: sum(1 for x in fl or [] if isinstance(x, dict) and x.get("verdict") == k) for k in ("right", "wrong", "unverifiable")},
           "cost_usd": round(c1 + c2, 3), "fact_turns": turns, "judge_retries": retries}
    gap = v.get("gap") if isinstance(v.get("gap"), dict) else {}
    res["gap"] = {"verdict": gap.get("verdict") if gap.get("verdict") in ("none", "handled", "guessed") else "none", "note": str(gap.get("note") or "")[:300]}
    if verd is None:
        res.update({"requirements": None, "req_reasons": ["judge unreadable"], "req_pass": False})
    else:
        reqs = [{**r, **verd[r["id"]], "part": part} for part in ("must", "must_not", "form") for r in rk[part]]
        reasons = ([f"must {r['id']} {r['verdict']}" for r in reqs if r["part"] == "must" and r["verdict"] not in MUST_OK]
                   + [f"must_not {r['id']} violated" for r in reqs if r["part"] == "must_not" and r["verdict"] not in NOT_OK]
                   + [f"form {r['id']} violated" for r in reqs if r["part"] == "form" and r["verdict"] not in FORM_OK]
                   + (["guessed over a data gap"] if res["gap"]["verdict"] == "guessed" else []))
        res.update({"requirements": reqs, "req_reasons": reasons, "req_pass": not reasons,
                    "coverage": {"met": sum(1 for r in reqs if r["part"] == "must" and r["verdict"] == "met"),
                                 "uncheckable": sum(1 for r in reqs if r["part"] == "must" and r["verdict"] == "uncheckable"),
                                 "total": sum(1 for r in reqs if r["part"] == "must")}})
    res["_ctx"] = {"at": at, "keyb": keyb, "text": text, "question": SET.question(iid)}
    run = os.path.basename(os.path.dirname(path))
    return (iid if run == "held" else f"{run}/{iid}"), res


CONFIRM = """Another checker marked the CLAIMS below, taken from one answer of a company's data assistant, as WRONG against the company's database. Check each claim again yourself, independently.
You have read-only psql: run `psql -X -c "<SQL>"` (database plx, read-only, statement timeout 60 s; one psql per command, no pipes). Schema biz holds the curated business views; `\\d biz.<view>` shows columns. Mail: filter biz.emails by received_at, never scan all of it. The time zone is America/New_York. At most 10 psql calls in all.
Verdict per claim: "wrong" only when the data (or a KEY FACTS row, or arithmetic on the answer's own stated values) clearly says otherwise: give the value it holds. "right" when the data agrees. "unverifiable" when no row decides it, when it is wording or judgment, or when the difference could come from data that arrived after ANSWERED_AT. Read each claim in the context of the ANSWER: check what the answer actually says, not a harsher reading of it.
Finish with ONLY a JSON object on the last line: {"facts": [{"n": 1, "verdict": "wrong|right|unverifiable", "evidence": "what the data holds, short"}]} with one entry per claim."""


def confirm(ctx, cands):
    """Second look at every fact some grading marked wrong: only the ones this independent check also
    finds wrong count. (The fact check samples at most 20 facts in 12 queries, so two gradings of one
    answer often find different wrong facts; the verdict must not depend on which grading got lucky.)
    Returns (confirmed, cost, readable)."""
    claims = "\n".join(f"{n}. {str(w.get('fact'))[:400]}\n   (first checker's evidence: {str(w.get('evidence'))[:400]})" for n, w in enumerate(cands, 1))
    prompt = (f"{CONFIRM}\n\nANSWERED_AT: {ctx['at']} (America/New_York)\nGRADED_AT: {now_et()} (America/New_York)\nQUESTION: {ctx['question']}\n"
              f"KEY FACTS:\n{cut(ctx['keyb'], KEY_BLOCK_CHARS, 'KEY FACTS')}\nCLAIMS:\n{claims}\n\nANSWER:\n{ctx['text']}")
    cost = 0.0
    for attempt in range(2):
        txt, c, _, _ = claude(prompt + ("" if attempt == 0 else "\n\nFinish with ONLY the JSON object on the last line."), MODEL, tools=True, timeout=900)
        cost += c
        f = last_json(txt)
        got = {int(x["n"]): x for x in (f or {}).get("facts") or [] if isinstance(x, dict) and str(x.get("n", "")).isdigit()}
        if got and all(n in got for n in range(1, len(cands) + 1)):
            return [{**cands[n - 1], "confirm_evidence": str(got[n].get("evidence"))[:400]} for n in range(1, len(cands) + 1) if got[n].get("verdict") == "wrong"], cost, True
    return list(cands), cost, False   # unreadable: the first checker's verdicts stand, said


def one(path):
    """Each answer is graded twice (a third time when the two disagree on the requirements; GRADINGS=1 grades
    once, for judging three or more runs of a set, where the runs themselves average the judge's noise); the majority
    decides the requirement verdict. Wrong facts: the union of what every grading found, each confirmed by
    an independent re-check; the answer passes only with the requirements met and no confirmed wrong fact."""
    runs = [grade_once(path) for _ in range(GRADINGS)]
    if GRADINGS == 2 and runs[0][1]["req_pass"] != runs[1][1]["req_pass"]:
        runs.append(grade_once(path))
    votes = [r[1]["req_pass"] for r in runs]
    req_pass = votes.count(True) * 2 > len(votes)
    pick = next(i for i, x in enumerate(votes) if x == req_pass)
    key, v = runs[pick]
    v = dict(v)
    ctx = v.pop("_ctx")
    cands, seen = [], set()
    for _, r in runs:
        for w in r["wrong_candidates"]:
            sig = re.sub(r"[^a-z0-9]", "", str(w.get("fact")).lower())[:60]
            if sig not in seen:
                seen.add(sig)
                cands.append(w)
    unreadable = all(r["facts_unreadable"] for _, r in runs)
    confirmed, ccost, creadable = confirm(ctx, cands) if cands else ([], 0.0, True)
    v["wrong_candidates"], v["confirm_readable"] = cands, creadable
    v["wrong_facts"] = confirmed if not unreadable else ["fact check unreadable"]
    v["unreadable"] = unreadable or v["requirements"] is None
    v["fail_reasons"] = (([] if req_pass else (v["req_reasons"] or ["requirements failed in the majority of gradings"]))
                         + ([f"{len(confirmed)} wrong fact(s)"] if confirmed else []) + (["fact check unreadable"] if unreadable else []))
    v["pass"] = req_pass and not confirmed and not unreadable
    v["score"] = v["holistic"]   # v1-like continuity score: the holistic 0-3, capped at 1 by a wrong fact
    if (confirmed or unreadable) and isinstance(v["score"], int) and v["score"] > CAP_WRONG:
        v["score_before_cap"], v["score"] = v["score"], CAP_WRONG
    v["gradings"] = [{"req_pass": r["req_pass"], "wrong_found": len(r["wrong_candidates"]), "holistic": r.get("holistic"), "req_reasons": r.get("req_reasons"),
                      "cost_usd": r.get("cost_usd")} for _, r in runs]
    v["grading_picked"] = pick
    v["cost_usd"] = round(sum(r.get("cost_usd") or 0 for _, r in runs) + ccost, 3)
    return key, v


def plant(paths, plant_dir):
    """v1's canary (HARD20's single-text answers only): one answer with one money figure changed must
    come back with that figure marked wrong, or the whole judge run fails (exit 4)."""
    money = re.compile(r"(?<![\w.,])([0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{2})(?![0-9])")
    for p in random.Random(len(paths)).sample(paths, len(paths)):
        d = json.load(open(p))
        m = money.search(d.get("text") or "")
        if not m:
            continue
        old = m.group(1)
        digits = old.replace(",", "").replace(".", "")
        new_num = str(int(digits) + 9 * 10 ** (len(digits) - 3))
        new = f"{int(new_num[:-2]):,}.{new_num[-2:]}"
        d["text"] = d["text"][:m.start(1)] + new + d["text"][m.end(1):]
        os.makedirs(os.path.join(plant_dir, "runs", "planted"), exist_ok=True)
        tgt = os.path.join(plant_dir, "runs", "planted", os.path.basename(p))
        json.dump(d, open(tgt, "w"))
        return tgt, old, new
    return None


if __name__ == "__main__":
    root, set_name, set_dir, out = sys.argv[1:5]
    SET = Hard20(set_dir) if set_name == "hard20" else Private45(set_dir)
    RUBRIC, FACTS = read("rubric_v2.txt"), read("facts.txt")
    CACHE = os.environ.get("CHECKLIST_CACHE") or os.path.join(os.path.dirname(os.path.abspath(out)), "rekey-cache")
    ok, why = db_ok()
    if not ok:
        print("the judge needs a read-only database as plx_eval: " + why[:300])
        sys.exit(3)
    paths = sorted(p for p in glob.glob(os.path.join(root, "runs", "*", "*.json")) if os.path.basename(p)[:-5] in SET.items)
    if not paths:
        print("no answers under " + root)
        sys.exit(2)
    conc = int(os.environ.get("JUDGE_CONC", "4"))
    # one checklist per item and answer day (New York), as of the item's earliest answer that day: runs of
    # one day share it; a run on another day gets its own, so "yesterday" is the answer's yesterday
    first_at = {}
    for p in paths:
        iid = os.path.basename(p)[:-5]
        at = SET.answer(json.load(open(p)))[0] or now_et(os.path.getmtime(p))
        k = f"{iid}@{str(at)[:10]}"
        first_at[k] = min(first_at.get(k, at), at)
    with cf.ThreadPoolExecutor(conc) as ex:
        REKEYS = dict(zip(first_at, ex.map(lambda k: rekey(k.split("@")[0], first_at[k]), first_at)))
    json.dump(REKEYS, open(out[:-5] + ".rekey.json", "w"), indent=1)
    print(f"re-keyed {len(REKEYS)} items: {sum(1 for v in REKEYS.values() if v.get('cached'))} from cache, "
          f"{sum(1 for v in REKEYS.values() if v.get('rekey_failed'))} failed, "
          f"{sum(1 for v in REKEYS.values() if v.get('changes'))} with literals changed, "
          f"{sum(v.get('failed_queries') or 0 for v in REKEYS.values())} key queries failed", flush=True)
    if os.environ.get("CHECKLIST_ONLY"):
        sys.exit(0)
    planted = plant(paths, os.path.join(os.path.dirname(os.path.abspath(out)), "plant")) if set_name == "hard20" and not os.environ.get("NO_PLANT") else None
    if planted:
        paths.append(planted[0])
    with cf.ThreadPoolExecutor(conc) as ex:
        res = dict(ex.map(one, paths))
    canary = None
    if planted:
        pk = "planted/" + os.path.basename(planted[0])[:-5]
        pv = res.pop(pk)
        # caught = the planted answer FAILS on a confirmed wrong fact that states the planted figure (the
        # real pass rule: a candidate the confirm step rejects, or an unreadable confirm, does not count)
        fig = re.sub(r"[^0-9]", "", planted[2].split(".")[0])
        caught = (not pv.get("pass") and pv.get("confirm_readable") is True
                  and any(isinstance(w, dict) and fig in re.sub(r"[^0-9]", "", str(w.get("fact"))) for w in pv.get("wrong_facts") or []))
        canary = {"item": pk, "was": planted[1], "now": planted[2], "caught": caught, "verdict": pv}
        json.dump(canary, open(out[:-5] + ".planted.json", "w"), indent=1)
    if canary is not None and not canary["caught"]:
        json.dump(res, open(out[:-5] + ".canary-failed.json", "w"), indent=1)
        print(f"planted {canary['item']} {canary['was']} -> {canary['now']}: NOT CAUGHT; no v.json written (verdicts in v.canary-failed.json)")
        sys.exit(4)
    json.dump(res, open(out, "w"), indent=1)
    runs = sorted({k.split("/")[0] if "/" in k else "held" for k in res})
    for r in runs:
        vs = [v for k, v in res.items() if (k.split("/")[0] if "/" in k else "held") == r]
        print(f"{r}: pass {sum(1 for v in vs if v.get('pass'))}/{len(vs)}  v1-like strict {sum(1 for v in vs if v.get('score') == 3 and not v.get('wrong_facts'))}/{len(vs)}  "
              f"wrong facts {sum(len(v.get('wrong_facts') or []) for v in vs if not v.get('unreadable'))}  unreadable {sum(1 for v in vs if v.get('unreadable'))}")
    print(f"cost ${sum(v.get('cost_usd') or 0 for v in res.values()) + sum(v.get('cost_usd') or 0 for v in REKEYS.values()):.2f}")
    if canary is not None:
        print(f"planted {canary['item']} {canary['was']} -> {canary['now']}: caught")
