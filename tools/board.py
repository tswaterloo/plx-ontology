#!/usr/bin/env python3
"""
Read-only, no model calls, under 60 s. Reds first; exit 1 when any red exists.
A probe that cannot run prints "unknown (why)" and counts as red: a board must
never hide a broken probe.
Piece lists: tools/board_pieces.json (edit when a spec changes).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
REPO = "/data/OntologyProject"
CFG = {
    "repo": REPO,
    "pieces": os.path.join(os.path.dirname(os.path.abspath(__file__)), "board_pieces.json"),
    "master_glob": "/data/scratch/MASTER-11*.md",
    "lander_log": "/data/scratch/landq-batch.log",
    "spark_runs": "/data/scratch/runs/spark",
    "release": "/data/plx-releases/current/RELEASE.json",
    "alarms": "/data/plx-state/ops-alarms/status.json",
    "leak": "/data/plx-state/exclusion-leak/status.json",
    "usage_glob": "/data/plx-state/usage/usage-*.jsonl",
    "ssh_config": "/data/plx-state/ts-petra/ssh_config",
    "standby": "host=/run/plx-standby-pg dbname=plx user=plx_api",
    "api": "http://127.0.0.1:8780/api/health",
    "state": "/data/scratch/board-state.json",
    "runs_out": "/data/scratch/board-runs.jsonl",
    "sparks": ["s7d3d", "sb4ec"],
    "view_max_min": 30, "stale_branch_min": 90, "api_max_s": 0.1,
    "load_box": 16, "load_spark": 20, "spark_free_gb": 15, "data_gb": 66, "root_gb": 10,
    "standby_lag_s": 300, "usage_limit_per_h": 18.0,
}
OK, RED, UNK = "ok", "red", "unknown"


class Sig:
    def __init__(self, section, name, state, line, code=""):
        self.section, self.name, self.state, self.line, self.code = section, name, state, line, code

    def as_dict(self):
        return dict(section=self.section, name=self.name, state=self.state, line=self.line, code=self.code)


def run(cmd, timeout=15, shell=False):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=shell)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def git(*a, timeout=20):
    rc, out, err = run(["git", "-C", CFG["repo"], *a], timeout)
    if rc:
        raise RuntimeError(f"git {a[0]} rc {rc}: {err[:80]}")
    return out


def psql(sql, timeout=20):
    rc, out, err = run(["psql", CFG["standby"], "-Atc", sql, "-v", "ON_ERROR_STOP=1"], timeout)
    if rc:
        raise RuntimeError("standby psql: " + (err or "rc %d" % rc)[:100])
    return [r.split("|") for r in out.splitlines() if r]


def jload(path):
    with open(path) as f:
        return json.load(f)


def guarded(section, name, fn, code=""):
    """Run one probe; any failure or timeout becomes 'unknown (why)', never a crash."""
    try:
        r = fn()
    except subprocess.TimeoutExpired as e:
        return [Sig(section, name, UNK, f"unknown (timed out after {e.timeout:g}s)", code)]
    except Exception as e:  # a broken probe is a finding, not an exception
        return [Sig(section, name, UNK, f"unknown ({type(e).__name__}: {str(e)[:90]})", code)]
    return r if isinstance(r, list) else [r]


# ---- pure parsers (tested against fixtures) --------------------------------

def parse_lander(text, since_min, now):
    """Lander log lines carrying a failure word, newer than since_min. Times are 'H:MM AM/PM' ET."""
    hits = []
    for ln in text.splitlines():
        m = re.match(r"(\d{1,2}):(\d\d) (AM|PM) (.*)", ln)
        if not m or not re.search(r"NOT LANDED|conflict|skipped lane|dropped|HOLD", m.group(4)):
            continue
        h = int(m.group(1)) % 12 + (12 if m.group(3) == "PM" else 0)
        t = now.replace(hour=h, minute=int(m.group(2)), second=0, microsecond=0)
        if t > now:
            t -= dt.timedelta(days=1)
        if (now - t).total_seconds() <= since_min * 60:
            hits.append(ln[:140])
    return hits


def outside_spec(changed, allowed):
    """Files changed that are neither in the piece's list nor under a tests dir. Empty list = no spec list."""
    if not allowed:
        return []
    ok = set(allowed)
    return [f for f in changed
            if f not in ok and not re.search(r"(^|/)(tests?|fixtures)/", f)
            and not any(f.startswith(a.rstrip("/") + "/") for a in ok)]


def stale_views(rows, now, max_min):
    """rows: (view, built_at iso). Returns (oldest_min, [(view, min)] over max)."""
    ages = []
    for v, b in rows:
        t = dt.datetime.fromisoformat(b)
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        ages.append((v, (now - t).total_seconds() / 60))
    ages.sort(key=lambda x: -x[1])
    return (ages[0][1] if ages else None), [a for a in ages if a[1] > max_min]


def parse_since(s):
    m = re.fullmatch(r"(\d+)([mh])", s)
    if not m:
        raise SystemExit("--since wants 30m or 2h")
    return int(m.group(1)) * (60 if m.group(2) == "h" else 1)


# ---- table B: system signals ----------------------------------------------

def p_refresh():
    rc, out, _ = run(["systemctl", "is-failed", "plx-business-views"], 8)
    if out == "failed":
        return Sig("sys", "refresh", RED, "business views refresh unit is failed", "R1")
    return Sig("sys", "refresh", OK, f"refresh unit {out or 'ok'}")


def p_views(now):
    rows = psql("select view, built_at from biz.state")
    oldest, bad = stale_views(rows, now, CFG["view_max_min"])
    if not rows:
        return Sig("sys", "views", UNK, "unknown (biz.state is empty)", "R1")
    if bad:
        return Sig("sys", "views", RED, f"{len(bad)} of {len(rows)} views older than {CFG['view_max_min']} min; oldest {bad[0][0]} {bad[0][1]:.0f} min", "R1")
    return Sig("sys", "views", OK, f"{len(rows)} views, oldest {oldest:.0f} min")


def p_capture():
    d = jload(CFG["alarms"])
    checked = dt.datetime.fromisoformat(d["checked_at"].replace("Z", "+00:00"))
    age = (dt.datetime.now(dt.timezone.utc) - checked).total_seconds() / 60
    caps = [c for c in d["checks"] if re.match(r"capture:(?!.*progress)", c["name"]) and "backlog" not in c["name"]]
    bad = [c for c in caps if c["state"] != "ok"]
    ages = " ".join(f"{c['name'][8:]}={c['value']:.0f}m" for c in caps if isinstance(c.get("value"), (int, float)))
    out = []
    if age > 15:
        out.append(Sig("sys", "alarm-file", RED, f"ops-alarms status is {age:.0f} min old (checker stopped?)", "R1"))
    if bad:
        out.append(Sig("sys", "capture", RED, "capture late: " + ", ".join(f"{c['name'][8:]} {c['value']:.0f}m" for c in bad), "capture lane"))
    else:
        out.append(Sig("sys", "capture", OK, ages))
    return out


def p_alarms():
    d = jload(CFG["alarms"])
    lv = {}
    for o in d.get("open", []):
        lv[o.get("level", "?")] = lv.get(o.get("level", "?"), 0) + 1
    txt = ", ".join(f"{k} {v}" for k, v in sorted(lv.items())) or "none open"
    unk = [c["name"] for c in d["checks"] if c["state"] == "unknown"]
    out = [Sig("sys", "alarms", RED if lv.get("critical") else OK, "alarms: " + txt, "act now" if lv.get("critical") else "")]
    if unk:
        out.append(Sig("sys", "alarm-probes", UNK, "unknown (alarm checks without a value: " + ", ".join(unk[:4]) + ")"))
    rt = next((c for c in d["checks"] if c["name"] == "restore_test"), None)
    if rt and rt["state"] != "ok":
        out.append(Sig("sys", "restore-test", RED, "PB10 restore test: " + rt.get("line", "not ok")[:90], "PB10"))
    return out


def p_leak():
    d = jload(CFG["leak"])
    served = d.get("served", {})
    bad = {k: v for k, v in served.items() if v}
    if not d.get("ok", False) or bad:
        return Sig("sys", "leak", RED, f"exclusion leak not clean: {bad or 'ok false'}", "R4")
    return Sig("sys", "leak", OK, f"leak scan 0 ({d['checked_at'][11:16]}Z)")


def p_load():
    la = open("/proc/loadavg").read().split()[:3]
    out = [Sig("sys", "load-box", RED if float(la[2]) > CFG["load_box"] else OK,
               "box load " + "/".join(la), "R12")]
    for h in CFG["sparks"]:
        out += guarded("sys", f"load-{h}", lambda h=h: spark(h))
    return out


def spark(h):
    rc, o, e = run(["ssh", "-F", CFG["ssh_config"], "-o", "ConnectTimeout=6", "-o", "BatchMode=yes", h,
                    "cut -d' ' -f1-3 /proc/loadavg; free -g | awk '/Mem/{print $7}'; pgrep -fa 'spark_run|plan_resident|build.sh|nightly' | head -2 | wc -l"], 14)
    if rc:
        raise RuntimeError(f"ssh {h} rc {rc} {e[:60]}")
    l = o.splitlines()
    la = l[0].split()
    free, jobs = float(l[1]), int(l[2])
    bad = float(la[2]) > CFG["load_spark"] or free < CFG["spark_free_gb"]
    return Sig("sys", f"load-{h}", RED if bad else OK,
               f"{h} load {'/'.join(la)}, {free:g} GB free, night jobs {jobs}", "R12")


def p_disk():
    rc, o, _ = run(["df", "-BG", "--output=avail", "/data", "/"], 8)
    d, r = [int(x.rstrip("G")) for x in o.split()[1:3]]
    bad = d < CFG["data_gb"] or r < CFG["root_gb"]
    return Sig("sys", "disk", RED if bad else OK, f"disk free /data {d} GB, / {r} GB", "R5")


def p_standby():
    rows = psql("select pg_is_in_recovery(), coalesce(extract(epoch from now()-pg_last_xact_replay_timestamp()),-1)")
    rec, lag = rows[0][0], float(rows[0][1])
    if rec != "t":
        return Sig("sys", "standby", RED, "standby is not in recovery (not streaming)", "standby")
    return Sig("sys", "standby", RED if lag > CFG["standby_lag_s"] else OK, f"standby replay delay {lag:.0f} s (primary-side bytes need the primary)", "pause writers")


def p_api():
    rc, o, e = run(["curl", "-s", "-m", "5", "-o", "/dev/null", "-w", "%{http_code} %{time_total}", CFG["api"]], 8)
    code, t = o.split()
    bad = code != "200" or float(t) > CFG["api_max_s"]
    out = [Sig("sys", "api", RED if bad else OK, f"api health {code} in {float(t) * 1000:.0f} ms", "SERVE next")]
    out += guarded("sys", "latency", p_latency)
    return out


def p_latency():
    rc, o, e = run(["journalctl", "-u", "plx-api", "--since", "-1h", "--no-pager", "-q", "-g", "operator_api.latency"], 12)
    if rc or not o:
        raise RuntimeError("latency log unreadable (journal needs the systemd-journal group)" if "not seeing" in e or not o else e[:80])
    return Sig("sys", "latency", OK, f"latency log: {len(o.splitlines())} lines last hour (share <= 100 ms not parsed)")


def p_lander(since):
    txt = open(CFG["lander_log"]).read()[-60000:]
    hits = parse_lander(txt, since, dt.datetime.now(ET))
    if hits:
        return Sig("sys", "lander", RED, f"{len(hits)} lander line(s) in {since} min; last: {hits[-1][:100]}", "R6/R7")
    return Sig("sys", "lander", OK, f"lander: no skips/conflicts in {since} min")


def p_holds():
    rc, o, _ = run("systemctl list-timers --all 'plx-*' --no-pager | awk '$1==\"-\" && $2==\"-\"{print $(NF-1)}'", 10, shell=True)
    names = []
    for t in (x for x in o.split() if x.endswith(".timer")):
        svc = t[:-6] + ".service"  # a timer idle only because its run is in progress is not a hold
        if run(["systemctl", "is-active", svc], 6)[1] not in ("active", "activating"):
            names.append(t)
    return Sig("sys", "holds", RED if names else OK,
               f"{len(names)} plx timers with no next run and no run in progress: {', '.join(names[:3])}" if names else "no timer without a next run", "start or hold with --until")


def p_usage():
    files = sorted(glob.glob(CFG["usage_glob"]))[-2:]
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    tot = 0.0
    for f in files:
        with open(f) as fh:
            for ln in fh:
                if '"api_request"' not in ln:
                    continue
                d = json.loads(ln)
                if dt.datetime.fromisoformat(d["ts"].replace("Z", "+00:00")) >= cutoff:
                    tot += float(d["attrs"].get("cost_usd", 0))
    return Sig("sys", "usage", RED if tot > CFG["usage_limit_per_h"] else OK,
               f"usage last hour ${tot:.2f} (all sessions on this box; week % not in the meter file)", "R11")


def p_reviewed_not_main(now):
    txt = open(sorted(glob.glob(CFG["master_glob"]))[-1]).read()
    pend = []
    for ln in txt.splitlines():
        m = re.search(r"(\d{1,2}:\d\d [AP]M) ET.*?\bPASS\b.*?(lane/[\w./-]+)@([0-9a-f]{8,})", ln)
        if m:
            rc, _, _ = run(["git", "-C", CFG["repo"], "merge-base", "--is-ancestor", m.group(3), "origin/main"], 10)
            if rc:
                pend.append(m.group(2))
    return Sig("sys", "reviewed-not-main", RED if pend else OK,
               f"PASS but not on main: {', '.join(pend[-3:])}" if pend else "every PASS line is on main", "R6/R7")


def p_train():
    rc, o, e = run(["ssh", "-F", CFG["ssh_config"], "-o", "ConnectTimeout=6", "-o", "BatchMode=yes", "sb4ec", "tail -2 ~/train-b/steps.log"], 14)
    if rc:
        raise RuntimeError(f"train-b steps.log: {(e or 'rc %d' % rc)[:70]}")
    return Sig("sys", "train", OK, "train B: " + o.splitlines()[-1][:100])



def load_pieces():
    return jload(CFG["pieces"])


def resolve_branch(piece):
    if piece.get("branch"):
        return piece["branch"]
    out = git("for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/remotes/origin/" + piece["branch_glob"].replace("lane/", "lane/", 1))
    first = out.splitlines()[0] if out else ""
    return first[len("origin/"):] if first else ""


def lane_signals(lane, spec, master, since):
    pieces = [p for p in spec["pieces"] if p["lane"] == lane]
    if not pieces:
        raise RuntimeError("no pieces for lane in board_pieces.json")
    pid = spec.get("active", {}).get(lane)
    piece = next((p for p in pieces if p["piece"] == pid), pieces[0])
    br = resolve_branch(piece)
    sec, nm = "lane", f"{lane}"
    if not br:
        return [Sig(sec, nm, UNK, f"{lane} {piece['piece']}: unknown (no origin branch matches {piece['branch_glob']})", "6.1 stall")]
    ref = "origin/" + br
    sha, age_s, subj = git("log", "-1", "--format=%H|%ct|%s", ref).split("|", 2)
    age = (time.time() - int(age_s)) / 60
    base = git("merge-base", "origin/main", ref)
    changed = git("diff", "--name-only", base, ref).splitlines()
    outside = outside_spec(changed, piece["files"])
    sh = git("diff", "--shortstat", base, ref)
    dels = git("diff", "--diff-filter=D", "--name-only", base, ref).splitlines()
    logs = sorted(glob.glob(f"{CFG['spark_runs']}/{sha[:10]}-*.log"), key=os.path.getmtime)
    if logs:
        tail = open(logs[-1], errors="replace").read()[-400:]
        s = re.findall(r"\d+ modules:.*", tail)
        tests = "tests ok" if s and re.search(r", 0 FAIL", s[-1]) else "tests FAIL/incomplete"
    else:
        tests = "no spark log"
    mine = [l for l in master if br in l or sha[:10] in l]
    rev = "no review line"
    for l in reversed(mine):
        k = re.search(r"REVIEW NEEDED|PASS|CHANGES_REQUIRED", l)
        if k:
            rev = k.group(0)
            break
    nchg = sum(1 for l in mine if "CHANGES_REQUIRED" in l)
    on_main = run(["git", "-C", CFG["repo"], "merge-base", "--is-ancestor", sha, "origin/main"], 10)[0] == 0
    design = any("design" in l.lower() and piece["piece"] in l for l in master)
    reds = []
    if age > CFG["stale_branch_min"] and not on_main:
        reds.append(f"branch idle {age:.0f} min")
    if outside:
        reds.append(f"{len(outside)} file(s) outside spec, first {outside[0]}")
    if nchg >= 2:
        reds.append("second CHANGES_REQUIRED (R8)")
    if rev in ("REVIEW NEEDED", "PASS") and tests != "tests ok" and not on_main:
        reds.append(tests)
    line = (f"{lane} {piece['piece']} {br}@{sha[:10]}: {age:.0f} min old, outside-spec {len(outside)}, deleted files {len(dels)}, "
            f"{tests}, {rev}, {'on main' if on_main else 'not on main'}, design {'posted' if design else 'not posted'}; {sh.strip()[:60]}")
    return [Sig(sec, nm, RED if reds else OK, line + ("  <- " + "; ".join(reds) if reds else ""), "6.1/3.4")]


def p_deployed(spec):
    rel = jload(CFG["release"])["sha"]
    main = git("rev-parse", "origin/main")
    ahead = git("rev-list", "--count", f"{rel}..origin/main")
    return Sig("head", "release", OK, f"live release {rel[:10]}; main {main[:10]}; {ahead} commits main is ahead")


def p_clocks(reds_views, now):
    st = {}
    try:
        st = jload(CFG["state"])
    except FileNotFoundError:
        pass
    if reds_views:
        st["pb1_reset_at"] = now.isoformat()
    st.setdefault("pb1_reset_at", now.isoformat())
    try:
        json.dump(st, open(CFG["state"], "w"))
    except OSError:
        pass
    t = dt.datetime.fromisoformat(st["pb1_reset_at"])
    h = (now - t).total_seconds() / 3600
    pb1 = Sig("clock", "PB1", OK if h >= 24 else RED, f"PB1 freshness clock {h:.1f} h of 24 (board has tracked it since the first run; earliest bar time {(t + dt.timedelta(hours=24)).astimezone(ET):%a %I:%M %p} ET)", "")
    return [pb1, Sig("clock", "PB10", UNK, "unknown (restore-test start time is not published; see restore-test line)"),
            Sig("clock", "PB6", UNK, "unknown (shadow scoring not started: needs AS1)")]


def p_pb(spec, deployed_for):
    out = []
    for pb, piece in sorted(spec.get("pb", {}).items(), key=lambda kv: int(kv[0][2:])):
        if piece:
            out.append(Sig("pb", pb, UNK, f"{pb}: not yet: needs {piece} (command in 4.5; not measurable here)"))
        else:
            out.append(Sig("pb", pb, UNK, f"{pb}: not measurable by the board; see restore-test line"))
    return out


# ---- assembly -------------------------------------------------------------

def collect(args):
    now = dt.datetime.now(dt.timezone.utc)
    spec = load_pieces()
    try:
        master = open(sorted(glob.glob(CFG["master_glob"]))[-1]).read().splitlines()
    except Exception:
        master = []
    jobs = [("refresh", p_refresh), ("views", lambda: p_views(now)), ("capture", p_capture), ("alarms", p_alarms),
            ("leak", p_leak), ("load", p_load), ("disk", p_disk), ("standby", p_standby), ("api", p_api),
            ("lander", lambda: p_lander(args.since)), ("holds", p_holds), ("usage", p_usage),
            ("reviewed", lambda: p_reviewed_not_main(now)), ("train", p_train), ("release", lambda: p_deployed(spec))]
    lanes = [args.lane] if args.lane else sorted({p["lane"] for p in spec["pieces"]})
    for ln in lanes:
        jobs.append((f"lane {ln}", lambda ln=ln: lane_signals(ln, spec, master, args.since)))
    sigs = []
    with cf.ThreadPoolExecutor(8) as ex:
        futs = [ex.submit(guarded, "lane" if n.startswith("lane") else "sys", n, f) for n, f in jobs]
        for f in futs:
            sigs += f.result()
    for s in sigs:  # load probe returns nested guarded results already; keep order
        pass
    views_red = any(s.name == "views" and s.state == RED for s in sigs)
    sigs += p_clocks(views_red, now)
    if args.pb:
        sigs += p_pb(spec, None)
    return sigs, now


def render(sigs, now, args):
    head = [s for s in sigs if s.section == "head"]
    reds = [s for s in sigs if s.state in (RED, UNK) and s.section != "pb"]
    et = now.astimezone(ET).strftime("%a %b %d %I:%M %p ET")
    L = [f"BOARD {et}  " + "  ".join(s.line for s in head), ""]
    L.append(f"REDS ({len(reds)}) - unknown counts as red")
    L += [f"  [{'?' if s.state == UNK else '!'}] {s.name}: {s.line}" + (f"  -> {s.code}" if s.code else "") for s in reds] or ["  none"]
    for title, sec in (("CLOCKS", "clock"), ("LANES", "lane"), ("SYSTEM", "sys"), ("PB", "pb")):
        rows = [s for s in sigs if s.section == sec]
        if rows:
            L += ["", title] + [f"  {'ok ' if s.state == OK else 'RED' if s.state == RED else '?? '} {s.name}: {s.line}" for s in rows]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lane")
    ap.add_argument("--pb", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--since", default="60m", type=parse_since)
    ap.add_argument("--record", action="store_true", help="append the run to board-runs.jsonl (work.checks needs G3)")
    args = ap.parse_args(argv)
    sigs, now = collect(args)
    red = any(s.state in (RED, UNK) and s.section != "pb" for s in sigs)
    if args.json:
        print(json.dumps(dict(at=now.isoformat(), red=red, signals=[s.as_dict() for s in sigs]), indent=1))
    else:
        print(render(sigs, now, args))
    if args.record:
        with open(CFG["runs_out"], "a") as f:
            f.write(json.dumps(dict(at=now.isoformat(), red=red, signals=[s.as_dict() for s in sigs])) + "\n")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
