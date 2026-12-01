"""Row-level security off vs on by replay (Spark copy only, never the served database): usage
  python3 tools/rls_replay.py "<superuser dsn of the copy>" <reps>
Readers and probe words come from tools/rls_compare.py (cached in ~/rls-1130/readers.pkl, 0600;
recordings in ~/rls-1130/rec5.pkl, 0600: they hold real query words, never committed).
Spark copy only. Each real read (comms search/open through SqlTool) is recorded twice with
the real code: switch off and switch on (RLS enabled, the default enforced set). Then each
mode's own statements are replayed warm, interleaved (off/on, on/off ...), N times: DB time
per read, p50/p90, and the data rows of both modes compared (the scope check, settings and
clock statements left out). Prints labels, counts and ms only."""
import os, sys, json, time, pickle, re, datetime as dt
sys.path.insert(0, os.getcwd())
from unittest import mock
import psycopg
import tools.rls_compare as rc
from operating import ontology_tools_sql as ts
from operating.pg import rls
dsn = sys.argv[1]; os.environ["PLX_PG_DSN"] = dsn
reps = int(sys.argv[2])
admin = psycopg.connect(dsn, autocommit=True)
scopes, probe = pickle.load(open(os.path.expanduser("~/rls-1130/readers.pkl"), "rb"))
tag = admin.execute("SELECT exclusion FROM ontology.people_excluded_state LIMIT 1").fetchone()

class Rec:
    def __init__(self, pg, log): self.__dict__["_pg"], self.__dict__["_log"] = pg, log
    def __getattr__(self, k): return getattr(self._pg, k)
    def __setattr__(self, k, v): setattr(self._pg, k, v)
    def transaction(self, *a, **k):
        self._log.append([]); return self._pg.transaction(*a, **k)
    def execute(self, sql, params=None, **k):
        if not self._log: self._log.append([])
        self._log[-1].append((str(sql), params)); return self._pg.execute(sql, params, **k)

def reads(name):
    words, who = probe[name]["words"], probe[name]["senders"]
    def opened(t):
        got = t.comms_search({"participant": who[0], "limit": 5}, name)
        c = [d.get("citation") for d in got.get("documents") or [] if isinstance(d, dict)]
        return t.comms_open({"citation": c[0]}, name) if c else None
    out = [(f"search_w{i}", lambda t, w=w: t.comms_search({"query": w, "limit": 20}, name))
           for i, w in enumerate(words[:4])]
    out += [(f"person_w{i}", lambda t, w=w: t.person_search({"query": w, "limit": 20}, name))
            for i, w in enumerate(words[:2])]
    out += [("who", lambda t: t.comms_search({"participant": who[0], "limit": 20}, name)),
            ("who_since", lambda t: t.comms_search({"participant": who[0], "since": "2026-09-01", "limit": 20}, name)),
            # a party with query words: its own rows first (``comms_search.PARTY_ROWS``)
            ("who_words", lambda t: t.comms_search({"participant": who[0], "query": words[0], "limit": 20}, name)),
            ("who_open", opened)]
    grant = ts.reader_grant(scopes[name], full=scopes[name].full)
    for label, stmt, person in (
            ("sql_domains", "SELECT sender_domain, count(*) FROM emails GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 50", False),
            ("sql_orders", "SELECT count(*), count(DISTINCT handle) FROM sales_order_lines", False),
            ("sql_records", "SELECT handle FROM records ORDER BY handle LIMIT 500", False),
            ("page_orders", "SELECT handle FROM sales_orders ORDER BY handle LIMIT 300", True),
            ("page_items", "SELECT count(*) FROM page_items", True)):
        out.append((label, lambda t, stmt=stmt, person=person: ts.scoped_read(
            t.base.store.conn._pg, ts.Door(grant), lambda p: p.execute(stmt).fetchall(), 0,
            person=person)))
    w0 = words[0]
    for label, stmt, args in (
            ("app_records", "SELECT handle FROM biz.records ORDER BY handle LIMIT 500", ()),
            ("app_order_lines", "SELECT count(*) FROM biz.sales_order_lines", ()),
            ("app_chunks", "SELECT chunk_id FROM search.chunks WHERE tsv @@ plainto_tsquery('simple', %s) ORDER BY chunk_id LIMIT 200", (w0,)),
            ("app_mail_subject", "SELECT handle FROM biz.emails WHERE subject ILIKE %s ORDER BY handle LIMIT 300", (f"%{w0}%",))):
        def app(t, stmt=stmt, args=args):
            pg = t.base.store.conn._pg
            with pg.transaction():
                return pg.execute(stmt, args).fetchall()
        out.append((label, app))
    return out

def record(mode):
    rec = {}
    (rls.enable if mode == "on" else rls.disable)(admin)
    env = {} if mode == "on" else {rls.OFF_ENV: "off"}
    for name, scope in scopes.items():
        teams = {k: "-infinity" for k in scope.audience_keys if k.startswith("teams:chat:")}
        for label, fn in reads(name):
            log = []; pg = rc.app_connect(dsn)
            tool = rc.tool_for(Rec(pg, log), scope, dt.datetime.now(dt.timezone.utc))
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(ts, "_people_tag", return_value=tag[0] if tag else ""), \
                 mock.patch.object(ts, "_teams_windows", return_value=teams), \
                 mock.patch.object(ts, "_transcript_reader", return_value={"full": scope.full, "ids": []}):
                try: fn(tool); ok = "ok"
                except Exception as e: ok = type(e).__name__
            pg.close()
            rec[(name, label)] = [t for t in log if t]
            print("rec", mode, name, label, ok, flush=True)
    return rec

SKIP = re.compile(r"set_config|current_user|pg_is_in_recovery|comms_units|current_setting\('plx\.rls'")
def run_txn(pg, txn):
    """(ms, rows, None) or, a statement failing (the count's own 5 s limit, the copy's
    temp_file_limit), (ms until it failed, None, the error's name)."""
    t0 = time.perf_counter(); rows = []
    try:
        with pg.transaction():
            pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for sql, params in txn:
                cur = pg.execute(sql, params)
                if cur.description:
                    got = cur.fetchall()
                    if not SKIP.search(sql): rows.append(((sql, repr(params)), sorted(map(repr, got))))
    except psycopg.Error as e:
        return (time.perf_counter() - t0) * 1000, None, type(e).__name__
    return (time.perf_counter() - t0) * 1000, rows, None

def same_rows(off, on):
    """The rows of the read's main statements (the search, open and count statements: each
    mode's code writes them in its own text, the dates views and the word estimate on), in
    order, and of every other statement both modes ran with the same text and parameters."""
    big = lambda txns: [r for txn in txns for k, r in txn if len(k[0]) > 1500]
    a = {k: r for txn in off for k, r in txn if len(k[0]) <= 1500}
    b = {k: r for txn in on for k, r in txn if len(k[0]) <= 1500}
    return big(off) == big(on) and all(a[k] == b[k] for k in set(a) & set(b))

# RLS_REC / RLS_OUT: another recording and summary (a new code's statements); default the 11-30 ones
path = os.path.expanduser(os.environ.get("RLS_REC", "~/rls-1130/rec5.pkl"))
if os.path.exists(path): recs = pickle.load(open(path, "rb"))
else:
    recs = {"off": record("off"), "on": record("on")}
    pickle.dump(recs, open(path, "wb")); os.chmod(path, 0o600)
rls.enable(admin)   # RLS on for the tables; plx_api's off statements read them under its true policy
st = rls.status(admin); print("enforced", sum(v["rls"] for v in st["tables"].values()), "problems", st["problems"], flush=True)
def mode_is(mode):
    """Off: the functions as a database never enabled has them (a constant-true policy adds
    no condition, so plx_api's off statements plan as without RLS); on: as ``enable`` leaves
    them (LEAKPROOF is global: the owner's statements, which keep the API's role, plan under
    it too)."""
    for fn in rls.LEAKPROOF:
        admin.execute(f"ALTER FUNCTION {fn} {'' if mode == 'on' else 'NOT '}LEAKPROOF")
pg = rc.app_connect(dsn); pg.autocommit = False
pg.prepare_threshold = None   # every run planned as the code's first run is
q = lambda xs, p: sorted(xs)[min(len(xs)-1, round(p*(len(xs)-1)))]
summary = []
pairs_of = {}
for key in recs["off"]:
    off_t, on_t = recs["off"].get(key, []), recs["on"].get(key, [])
    if len(off_t) != len(on_t) or not off_t:
        print("skip", *key, "transactions", len(off_t), "vs", len(on_t), flush=True); continue
    pairs_of[key] = list(zip(off_t, on_t))
# every transaction is kept: a failed one (a statement limit) counts its time until it failed
# and is counted as failed per mode; rows are compared on the runs that succeeded in both
t = {k: {"off": [], "on": []} for k in pairs_of}
fails = {k: {"off": {}, "on": {}} for k in pairs_of}
rows = {k: [] for k in pairs_of}
for i in range(reps + 1):   # a first pass warms both modes and is not counted
    got = {}
    for mode in (("off", "on") if i % 2 == 0 else ("on", "off")):
        mode_is(mode)
        for key, pairs in pairs_of.items():
            tot, rws = 0.0, []
            for a, b in pairs:
                ms, r, err = run_txn(pg, a if mode == "off" else b); tot += ms; rws.append(r)
                if err and i:
                    fails[key][mode][err] = fails[key][mode].get(err, 0) + 1
            if i:
                t[key][mode].append(tot)
            got[(key, mode)] = rws
    for key in pairs_of:
        both = [(x, y) for x, y in zip(got[(key, "off")], got[(key, "on")]) if x is not None and y is not None]
        if both:
            rows[key].append(same_rows([x for x, _ in both], [y for _, y in both]))
    print("rep", i, "of", reps, flush=True)
for key in pairs_of:
    line = dict(reader=key[0], read=key[1], txns=len(pairs_of[key]),
                rows_same=f"{sum(rows[key])} of {len(rows[key])}",
                fails_off=fails[key]["off"], fails_on=fails[key]["on"],
                off_p50=round(q(t[key]["off"], .5), 1), off_p90=round(q(t[key]["off"], .9), 1),
                on_p50=round(q(t[key]["on"], .5), 1), on_p90=round(q(t[key]["on"], .9), 1))
    summary.append(line); print(json.dumps(line), flush=True)
json.dump(summary, open(os.path.expanduser(os.environ.get("RLS_OUT", "~/rls-1130/replay5.json")), "w"))
rls.drop(admin)
st = rls.status(admin)
print("after drop: switch", st["switch"], "rls tables", sum(v["rls"] for v in st["tables"].values()), flush=True)
