"""Plan identity, RLS off vs on (Spark copy only): python3 tools/rls_plans.py "<dsn>" after
tools/rls_replay.py recorded its statements (``RLS_REC``, default ~/rls-1130/rec5.pkl).
Plan identity (no timing noise): every recorded statement of every read, EXPLAIN (COSTS OFF)
as recorded with RLS off (the API's role, the functions as a database never enabled has
them) and with RLS on, the default enforced set and ``enable``'s LEAKPROOF marking, in the
reader's transaction as the on-mode code runs it (comms reads: the reader role, its held
units set). Plans are compared node by node (type, relation, index, join, keys, every
condition) with the comms policy's own term (``rls.comms_rule``: ``unit <@ held``) and its
one-row InitPlan left out, and InitPlan/SubPlan numbers ignored: what is compared is whether
the reader's statement reads what the API's does, the same way. Prints counts only."""
import json, os, pickle, re, sys
sys.path.insert(0, os.getcwd())
import psycopg, tools.rls_compare as rc
from operating.pg import rls

POLICY = re.compile(r"\(?(?:\w+\.)?unit OPERATOR\(" + re.escape(rls.OPS_SCHEMA)
                    + r"\.<@\) \(InitPlan \d+\)\.col1\)?")
KEYS = ("Node Type", "Relation Name", "Alias", "Index Name", "Join Type", "Strategy",
        "Scan Direction", "Index Cond", "Recheck Cond", "Hash Cond", "Merge Cond", "Join Filter",
        "Filter", "One-Time Filter", "Sort Key", "Presorted Key", "Group Key", "Order By",
        "Subplan Name", "Parent Relationship", "CTE Name", "Parallel Aware", "Workers Planned",
        "Inner Unique", "Partial Mode", "Command", "Function Name")
# ``as_set``: a condition's top-level AND terms compared as a set (row-level security orders
# a scan's conditions by security level first, so a cheap leakproof term may run earlier)
ORDERED = {"as_set": False}


def _outer(text):
    """``text`` without parentheses that wrap all of it."""
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for i, ch in enumerate(text):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and i < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def _terms(text):
    """The top-level AND terms of a condition."""
    text, out, depth, start, i = _outer(text), [], 0, 0, 0
    while i < len(text):
        ch = text[i]
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and text.startswith(" AND ", i):
            out.append(text[start:i])
            i += 5
            start = i
            continue
        i += 1
    out.append(text[start:])
    return [_outer(t) for t in out if t.strip()]


def cond(text):
    terms = [re.sub(r"(InitPlan|SubPlan) \d+", r"\1", t) for t in _terms(text)
             if not POLICY.fullmatch(t.strip())]
    return " AND ".join(sorted(terms) if ORDERED["as_set"] else terms)


def trivial(node):
    """A one-row InitPlan with nothing under it (a setting read once per statement: the
    policy's held units, the views' own setting checks)."""
    return node.get("Parent Relationship") == "InitPlan" and node["Node Type"] == "Result" \
        and not node.get("Plans")


def shape(node):
    out = {}
    for k in KEYS:
        v = node.get(k)
        if v is None:
            continue
        if isinstance(v, str):
            v = cond(v) if k not in ("Node Type", "Relation Name", "Alias", "Index Name") else v
            if not v:
                continue
        elif isinstance(v, list):
            v = [cond(x) if isinstance(x, str) else x for x in v]
        out[k] = v
    out["Plans"] = [shape(c) for c in node.get("Plans") or () if not trivial(c)]
    return out


def main():
    dsn = sys.argv[1]
    recs = pickle.load(open(os.path.expanduser(os.environ.get("RLS_REC", "~/rls-1130/rec5.pkl")),
                            "rb"))
    admin = psycopg.connect(dsn, autocommit=True)
    skip = re.compile(r"set_config|current_user|^\s*EXPLAIN|current_setting\('plx\.rls'")

    def plans(txns, setup):
        out = []
        pg = rc.app_connect(dsn); pg.autocommit = False
        for txn in txns:
            for i, (sql, params) in enumerate(txn):
                if skip.search(sql) or not sql.lstrip().upper().startswith(("SELECT", "WITH")):
                    continue
                try:
                    for s2, p2 in txn[:i]:
                        if "set_config" in s2: pg.execute(s2, p2)
                    setup(pg)
                    got = pg.execute("EXPLAIN (COSTS OFF, FORMAT JSON) " + sql, params).fetchone()[0]
                    got = json.loads(got) if isinstance(got, str) else got
                    one = []
                    for as_set in (False, True):
                        ORDERED["as_set"] = as_set
                        one.append(json.dumps(shape(got[0]["Plan"]), sort_keys=True))
                    out.append((sql, repr(params), *one))
                except psycopg.Error as e:
                    out.append((sql, repr(params), "ERR " + type(e).__name__, "ERR"))
                pg.rollback()
        pg.close()
        return out

    def marked(on):
        for fn in rls.LEAKPROOF:
            admin.execute(f"ALTER FUNCTION {fn} {'' if on else 'NOT '}LEAKPROOF")
    reads = list(recs["off"])
    rls.drop(admin)
    marked(False)
    off = {k: plans(recs["off"][k], lambda pg: None) for k in reads}
    rls.enable(admin)
    marked(True)
    # the reader role where the code sets it (comms search/open: as_role False), with a staff
    # reader's held units set (a value: the plan is the same for any); elsewhere the role the
    # recorded settings statement set (plx_sql_reader / plx_page_reader) or plx_api
    comms = lambda k: k[1].startswith(("search", "person", "who")) and k[0] != "owner"
    reader = lambda pg: pg.execute(f"SELECT set_config('{rls.UNITS_SETTING}', '{{[1,3)}}', true), "
                                   f"set_config('role', '{rls.READER_ROLE}', true)")
    on = {k: plans(recs["off"][k], reader if comms(k) else (lambda pg: None)) for k in reads}
    rls.drop(admin)
    for r in (rls.READER_ROLE, rls.FULL_ROLE):
        admin.execute(f"DROP ROLE IF EXISTS {r}")
    n = same = same_set = 0
    diff = {}
    for k in reads:
        for a, b in zip(off[k], on[k]):
            n += 1
            same += a[2] == b[2]
            same_set += a[3] == b[3]
            if a[3] != b[3]:
                diff.setdefault(k, 0)
                diff[k] += 1
    print("statements", n, "plan identical", same, "identical but for the order of a scan's "
          "conditions", same_set - same, "differing", n - same_set)
    print("reads with a differing plan", len(diff), "of", len(reads), sorted(diff.items())[:20])
    out = os.environ.get("RLS_PLANS_OUT")
    if out:   # the differing plans, for reading on the copy's host only (0600: real words)
        with open(os.path.expanduser(out), "w") as f:
            for k in reads:
                for a, b in zip(off[k], on[k]):
                    if a[2] != b[2]:
                        f.write(json.dumps({"read": list(k), "off": a[2], "on": b[2], "set": a[3] == b[3],
                                            "sql": a[0][:3000]}) + "\n")
        os.chmod(os.path.expanduser(out), 0o600)


if __name__ == "__main__":
    main()
