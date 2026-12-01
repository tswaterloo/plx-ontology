"""Audience keys stored as written vs as keyed tokens (``operating.crypto.audience``), on a
Spark build copy: the same readers through the real door code, row sets compared and timed.

Never against the served database. It makes two scratch databases on the copy's cluster
(``aud_plain_<n>``, ``aud_tok_<n>``) holding the door's tables as they are in the copy
(``search.chunks`` / ``entities`` / ``reader_bits`` narrowed to the columns the permission
filter reads, ``search.audience_units``, ``biz.access_classes`` / ``col_classes`` /
``class_counts`` / ``door_views`` / ``door_state``, migration 0050's shared key sets), the
second with every audience key replaced by its token (a fresh random root: a rehearsal key,
never a production one), both built the same way (CREATE TABLE AS, same indexes, ANALYZE).

Readers are modelled over the copy's real keys (as ``tools/rls_compare.py`` does): ``owner``
(every key and marking, the owner's key), ``staff-<n>`` (the shared families by pattern, a
prefix grant inside ``api:`` with one exact deny, the org chart, ONE mailbox and a seeded
quarter of the Teams chats, every marking but finance) and ``narrow`` (one BC company prefix
and one mailbox). The people exclusion names one real mailbox. Per reader and database:
``reader_grants`` and ``permissions.scope_for`` over the listed keys, ``door.reader_scope``
over the class tables, and three row reads (search.chunks and search.reader_bits by the
reader's key array, search.chunks by its shared key set): each read returns (count, a sum of
row-id hashes) so the row SETS are compared, not just counts. Rounds alternate plain and
token. Prints and writes counts, digests and timings only: never a key, a name or a row.

  python3 tools/audience_door_compare.py --src "host=... port=... dbname=plx" \\
      --admin "host=... port=... dbname=postgres" [--rounds 9] [--staff 4] [--out f.json]
"""
from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import statistics
import subprocess
import sys
import time
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NARROW = {
    "search.chunks": "chunk_id text, audience_key text, markings text[], kind text",
    "search.entities": "entity_id text, audience_key text, markings text[]",
    "search.reader_bits": "chunk_id text, audience_key text, markings text[]",
}
INDEXES = (
    "CREATE INDEX chunks_audience_key ON search.chunks (audience_key)",
    "CREATE UNIQUE INDEX chunks_pkey ON search.chunks (chunk_id)",
    "CREATE INDEX entities_audience_key ON search.entities (audience_key)",
    "CREATE INDEX reader_bits_audience ON search.reader_bits (audience_key)",
    "CREATE UNIQUE INDEX audience_units_pkey ON search.audience_units (audience_key)",
)
# the door's tables as the copy has them (columns measured 12-01), copied whole
DOOR_TABLES = {
    "biz.access_classes": "id int4 PRIMARY KEY, audience_keys text[], rec_marks text[], "
                          "doc_marks text[], blocked bool",
    "biz.col_classes": "id int4 PRIMARY KEY, marks jsonb, needs jsonb",
    "biz.class_counts": "view text, access_class int4, col_class int4, rows int8, "
                        "PRIMARY KEY (view, access_class, col_class)",
    "biz.door_views": "view text PRIMARY KEY, masked text[]",
    "biz.door_state": "one bool PRIMARY KEY, stamp int8, excluded_at text",
}


def _psql(args: list[str], dsn: str, sql: str, stdin: Any = None, stdout: Any = None) -> Any:
    return subprocess.Popen([*args, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", dsn, "-c", sql],
                            stdin=stdin, stdout=stdout)


def pipe(psql: list[str], src: str, select: str, dst: str, table: str) -> None:
    """``select`` on ``src`` streamed into ``table`` on ``dst`` (COPY text, no file)."""
    out = _psql(psql, src, f"COPY ({select}) TO STDOUT", stdout=subprocess.PIPE)
    into = _psql(psql, dst, f"COPY {table} FROM STDIN", stdin=out.stdout)
    out.stdout.close()
    if into.wait() != 0 or out.wait() != 0:
        raise SystemExit(f"copy into {table} failed")


def build(args: argparse.Namespace, tag: str) -> tuple[str, str, dict[str, str]]:
    import psycopg
    from operating.crypto import audience
    from operating.crypto.blind_index import BlindIndexer
    psql = [args.psql]
    names = (f"aud_plain_{tag}", f"aud_tok_{tag}")
    with psycopg.connect(args.admin, autocommit=True) as admin:
        for name in names:
            admin.execute(f"CREATE DATABASE {name}")
    plain, tok = (psycopg.conninfo.make_conninfo(args.admin, dbname=n) for n in names)
    started = time.time()
    for dst in (plain, tok):
        with psycopg.connect(dst, autocommit=True) as c:
            c.execute("CREATE SCHEMA search; CREATE SCHEMA biz; CREATE SCHEMA ontology; "
                      "CREATE SCHEMA stage")
            for table, cols in NARROW.items():
                c.execute(f"CREATE TABLE stage.{table.split('.')[1]} ({cols})")
            c.execute("CREATE TABLE stage.audience_units (audience_key text, sharing text, "
                      "label text, people text[], updated_at timestamptz)")
    # the copy's rows once into the plain database, then plain -> token database
    for table, cols in NARROW.items():
        names_ = ", ".join(c.split()[0] for c in cols.split(", "))
        pipe(psql, args.src, f"SELECT {names_} FROM {table}", plain, f"stage.{table.split('.')[1]}")
        pipe(psql, plain, f"SELECT * FROM stage.{table.split('.')[1]}", tok,
             f"stage.{table.split('.')[1]}")
    pipe(psql, args.src, "SELECT * FROM search.audience_units", plain, "stage.audience_units")
    pipe(psql, plain, "SELECT * FROM stage.audience_units", tok, "stage.audience_units")
    for dst in (plain, tok):
        with psycopg.connect(dst, autocommit=True) as c:
            for table, cols in DOOR_TABLES.items():
                c.execute(f"CREATE TABLE {table} ({cols})")
        for table, cols in DOOR_TABLES.items():
            names_ = ", ".join(dict.fromkeys(  # the column names, not the key clause
                x.split()[0] for x in cols.split(", ")
                if " " in x and not x.startswith("PRIMARY KEY")))
            pipe(psql, args.src, f"SELECT {names_} FROM {table}", dst, f"{table} ({names_})")
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "operating",
                               "pg", "migrations", "0050_reader_key_sets.sql")) as f:
            mig = f.read()
        with psycopg.connect(dst, autocommit=True) as c:
            c.execute(mig)
    # every key the copy holds, and its token under a fresh rehearsal root
    with psycopg.connect(plain, autocommit=True) as c:
        keys = sorted({k for (k,) in c.execute(
            "SELECT DISTINCT audience_key FROM stage.chunks UNION SELECT DISTINCT audience_key "
            "FROM stage.entities UNION SELECT DISTINCT audience_key FROM stage.reader_bits "
            "UNION SELECT audience_key FROM stage.audience_units UNION SELECT DISTINCT "
            "unnest(audience_keys) FROM biz.access_classes UNION SELECT DISTINCT "
            "jsonb_array_elements_text(n.value->'audience_keys') FROM biz.col_classes, "
            "jsonb_each(needs) n WHERE jsonb_typeof(n.value->'audience_keys') = 'array'")
            if k is not None})
    root = secrets.token_bytes(32)
    tokeniser = audience.Tokeniser(BlindIndexer(lambda: root))
    mapping = {k: tokeniser.key(k) for k in keys}
    for dst, mapped in ((plain, False), (tok, True)):
        with psycopg.connect(dst, autocommit=True) as c:
            c.execute("CREATE TABLE stage.map (key text PRIMARY KEY, tok text NOT NULL)")
            with c.cursor().copy("COPY stage.map FROM STDIN") as cp:
                for k, t in mapping.items():
                    cp.write_row((k, t if mapped else k))
            c.execute("ANALYZE stage.map")
            for table, cols in NARROW.items():
                short = table.split(".")[1]
                rest = ", ".join(f"s.{x.split()[0]}" for x in cols.split(", ")
                                 if x.split()[0] != "audience_key")
                c.execute(f"CREATE TABLE {table} AS SELECT {rest}, coalesce(m.tok, s.audience_key)"
                          f" AS audience_key FROM stage.{short} s LEFT JOIN stage.map m "
                          "ON m.key = s.audience_key")
            c.execute("CREATE TABLE search.audience_units AS SELECT coalesce(m.tok, s.audience_key)"
                      " AS audience_key, s.sharing, s.label, s.people, s.updated_at FROM "
                      "stage.audience_units s LEFT JOIN stage.map m ON m.key = s.audience_key")
            # the door's classes: every key of every class (and of every column need) mapped
            c.execute("UPDATE biz.access_classes a SET audience_keys = ARRAY(SELECT coalesce("
                      "m.tok, u.k) FROM unnest(a.audience_keys) WITH ORDINALITY u(k, o) LEFT "
                      "JOIN stage.map m ON m.key = u.k ORDER BY u.o)")
            for cid, needs in c.execute("SELECT id, needs FROM biz.col_classes").fetchall():
                if not isinstance(needs, dict):
                    continue
                out = {col: ({**n, "audience_keys": [mapping.get(k, k) if mapped else k
                                                     for k in n["audience_keys"]]}
                             if isinstance(n, dict) and isinstance(n.get("audience_keys"), list)
                             else n) for col, n in needs.items()}
                if out != needs:
                    c.execute("UPDATE biz.col_classes SET needs = %s WHERE id = %s",
                              (json.dumps(out), cid))
            c.execute("VACUUM FULL biz.access_classes")
            c.execute("VACUUM FULL biz.col_classes")
            for stmt in INDEXES:
                c.execute(stmt)
            c.execute("DROP SCHEMA stage CASCADE")
            c.execute("VACUUM ANALYZE")
    print(json.dumps({"built_s": round(time.time() - started, 1), "keys": len(keys)}),
          flush=True)
    return plain, tok, mapping


def readers(conn: Any, keys: list[str], staff: int, seed: int) -> list[tuple[str, Any, Any]]:
    """Real readers: the owner (a full reader) and ``staff`` staff readers, each the owner of
    a real mailbox of the copy (``search.audience_units``: personal, naming its own id),
    decided by the host's own builder (``ontology_host.case_host_policy``: the full-reader
    and staff scopes) over the copy's keys and units. The people exclusion names one other
    real mailbox's owner. Returns (name, actor, runtime)."""
    from types import SimpleNamespace
    from unittest import mock
    from integrations.people_exclusion import PeopleExclusion
    from ontology.types import Actor
    rng = random.Random(seed)
    owners = sorted(k.split(":", 1)[1] for k, sharing, people in conn.execute(
        "SELECT audience_key, sharing, people FROM search.audience_units "
        "WHERE audience_key LIKE 'mail:%%'").fetchall()
        if sharing == "personal" and people and k.split(":", 1)[1] in people)
    picked = rng.sample(owners, min(staff + 1, len(owners)))
    excluded, staff_ids = picked[0], picked[1:]
    # one exclusion object for the process, as ``permissions.load_exclusion`` keeps it
    guard = PeopleExclusion([excluded])

    class Allow:
        def allows(self, *_a) -> bool:
            return True

    def runtime(oid: str, unrestricted: bool) -> tuple[Any, Any]:
        actor = Actor("plx", frozenset({f"employee:{oid}"}), "restricted")
        ent = SimpleNamespace(
            actor=actor, principal=SimpleNamespace(object_id=oid, principal=f"employee:{oid}"),
            unrestricted=lambda: unrestricted, owner=lambda: unrestricted,
            full_read_covers=lambda _s: unrestricted, full_read=None)
        gate = mock.Mock(side_effect=lambda a: a)
        gate.entitlement = lambda _a: ent
        return actor, SimpleNamespace(
            employee_gate=gate, people_exclusion=guard,
            staff_shared_mailboxes=lambda: frozenset(),
            live=SimpleNamespace(audience=Allow()), mirror=SimpleNamespace(_audience=Allow))
    out = []
    actor, rt = runtime(rng.choice(owners), True)
    out.append(("owner", actor, rt))
    for n, oid in enumerate(staff_ids):
        actor, rt = runtime(oid, False)
        out.append((f"staff-{n}", actor, rt))
    return out


def measure(args: argparse.Namespace, plain: str, tok: str, mapping: dict[str, str]) -> dict:
    import psycopg
    from operating import audience_names
    from operating import ontology_tools_policy as otp
    from operating.pg import door, permissions
    from ontology import store_ddl
    back = {t: k for k, t in mapping.items() if t != k}
    store_keys = {}
    for name, dsn in (("plain", plain), ("tok", tok)):
        with psycopg.connect(dsn, autocommit=True) as c:
            store_keys[name] = tuple(sorted({k for (k,) in c.execute(
                "SELECT DISTINCT unnest(audience_keys) FROM biz.access_classes UNION "
                "SELECT DISTINCT audience_key FROM search.chunks")}))
    from operating.ontology_host import case_host_policy
    from operating.staff_scope import Unit
    conns = {n: psycopg.connect(d, autocommit=True) for n, d in (("plain", plain), ("tok", tok))}
    people = readers(conns["plain"], list(store_keys["plain"]), args.staff, args.seed)
    staff_units = {n: {k: Unit(sharing, frozenset(p or ())) for k, sharing, p in conns[n].execute(
        "SELECT audience_key, sharing, people FROM search.audience_units").fetchall()}
        for n in conns}
    audience_names.replace(back, active=True)   # loaded once, as an API process does
    host_keys = {n: list(store_keys[n]) for n in conns}
    times: dict[str, dict[str, dict[str, list[float]]]] = {}
    found: dict[str, dict[str, dict[str, Any]]] = {}

    def timed(bucket: dict, op: str, fn: Callable[[], Any]) -> Any:
        t0 = time.perf_counter()
        out = fn()
        bucket.setdefault(op, []).append((time.perf_counter() - t0) * 1000)
        return out

    for rnd in range(args.rounds):
        for arm in (("plain", "tok") if rnd % 2 == 0 else ("tok", "plain")):
            c = conns[arm]
            audience_names.ACTIVE = arm == "tok"   # the names stay loaded (one version)
            # one listing per write generation, shared by every reader (``ScopeCache``)
            shared = (permissions.audience_keys_in(c), permissions.units_in(c))
            for who, actor, runtime in people:
                bucket = times.setdefault(who, {}).setdefault(arm, {})
                otp._GRANTS.clear()
                exclusion = runtime.people_exclusion
                keys_now = host_keys[arm]   # the host's kept listing (``_reader_keys``)
                # the host's own policy decision over the store's keys and units (as written
                # today; on tokens: decided as written, built keyed both ways)
                pol = timed(bucket, "policy", lambda: case_host_policy(
                    runtime, actor, None, audience_keys=keys_now,
                    staff_units=staff_units[arm]))   # kept per write generation
                policy = pol
                timed(bucket, "list_keys", lambda: permissions.audience_keys_in(c))
                scope = timed(bucket, "search_scope", lambda: permissions.scope_for(
                    policy, actor, shared[0], units=shared[1], exclusion=exclusion))
                grants = timed(bucket, "grants", lambda: otp.reader_grants(
                    object(), pol, actor, store_keys[arm]))
                held = policy.held_markings(actor)
                sets = tuple(s for s in store_ddl.MARKING_SETS if set(json.loads(s)) <= held)
                decided = timed(bucket, "door", lambda: door.reader_scope(
                    c, "biz", audience_keys=grants[0], marking_sets=sets, held=(),
                    holds_every_doc=True))
                allowed, marks = list(scope.allowed_audience_keys), list(scope.held_markings)
                q = ("SELECT count(*), coalesce(sum(hashtextextended(chunk_id, 0)), 0) FROM "
                     "{t} c WHERE c.audience_key = ANY(%s::text[]) AND c.markings <@ %s::text[]")
                rows = timed(bucket, "chunks_rows", lambda: c.execute(
                    q.format(t="search.chunks"), (allowed, marks)).fetchone())
                bits = timed(bucket, "bits_rows", lambda: c.execute(
                    q.format(t="search.reader_bits"), (allowed, marks)).fetchone())
                raw = json.dumps(sorted(allowed))
                digest = c.execute("SELECT ontology.reader_key_set_put(%s)", (raw,)).fetchone()[0]
                viaset = timed(bucket, "keyset_rows", lambda: c.execute(
                    "SELECT count(*), coalesce(sum(hashtextextended(chunk_id, 0)), 0) FROM "
                    "search.chunks c WHERE c.audience_key IN (SELECT key FROM "
                    "ontology.reader_key_sets WHERE digest = %s) AND c.markings <@ %s::text[]",
                    (digest, marks)).fetchone())
                if rnd == 0:
                    un = (lambda ks: sorted(back.get(k, k) for k in ks)) if arm == "tok" else sorted
                    found.setdefault(who, {})[arm] = {
                        "grants": un(grants[0]), "allowed": un(allowed),
                        "countable": sorted((back.get(k, k), v)
                                            for k, v in scope.countable.items()),
                        "door": {k: v for k, v in decided["settings"].items()},
                        "withheld": decided["withheld"], "refused": decided["refused"],
                        "chunks": [int(x) for x in rows], "bits": [int(x) for x in bits],
                        "keyset": [int(x) for x in viaset]}
    for c in conns.values():
        c.close()
    audience_names.reset()
    report: dict[str, Any] = {"readers": {}}
    for who, arms in found.items():
        same = {part: arms["plain"][part] == arms["tok"][part] for part in arms["plain"]}
        stats = {}
        for arm in ("plain", "tok"):
            for op, xs in times[who][arm].items():
                xs = sorted(xs)
                stats.setdefault(op, {})[arm] = {
                    "p50": round(statistics.median(xs), 2),
                    "p90": round(xs[min(len(xs) - 1, int(round(0.9 * (len(xs) - 1))))], 2)}
        report["readers"][who] = {
            "identical": same, "keys_allowed": len(arms["plain"]["allowed"]),
            "chunk_rows": arms["plain"]["chunks"][0], "bits_rows": arms["plain"]["bits"][0],
            "door_classes": arms["plain"]["door"]["plx.classes"].count(",") + 1
            if arms["plain"]["door"]["plx.classes"] != "{}" else 0,
            "timings_ms": stats}
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="the build copy's plx database (read only)")
    ap.add_argument("--admin", required=True, help="the copy cluster's maintenance database")
    ap.add_argument("--psql", default="psql")
    ap.add_argument("--rounds", type=int, default=9)
    ap.add_argument("--staff", type=int, default=4)
    ap.add_argument("--seed", type=int, default=1201)
    ap.add_argument("--out")
    ap.add_argument("--keep", action="store_true", help="keep the two scratch databases")
    a = ap.parse_args(argv)
    tag = f"{os.getpid()}_{int(time.time()) % 100000}"
    plain = tok = None
    try:
        plain, tok, mapping = build(a, tag)
        report = measure(a, plain, tok, mapping)
        report["keys"] = len(mapping)
        report["tokenised"] = sum(1 for k, t in mapping.items() if k != t)
        text = json.dumps(report, indent=1, sort_keys=True)
        print(text)
        if a.out:
            with open(a.out, "w") as f:
                f.write(text)
        return 0 if all(all(r["identical"].values()) for r in report["readers"].values()) else 1
    finally:
        if not a.keep:
            import psycopg
            with psycopg.connect(a.admin, autocommit=True) as admin:
                for name in (f"aud_plain_{tag}", f"aud_tok_{tag}"):
                    admin.execute(f"DROP DATABASE IF EXISTS {name}")


if __name__ == "__main__":
    sys.exit(main())
