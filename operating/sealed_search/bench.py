"""Same results, same speed? Today's SQL retrievers against the sealed in-memory index, on real
questions from ``search.query_log``, on a Spark copy of the database. Writes aggregate numbers
and per-question metrics only (no question text, no chunk id, no unit name).

    python3 -m operating.sealed_search.bench questions --out q.json --n 60
    <plx-embed venv> -m operating.sealed_search.bench embed --questions q.json --out qv.npy
    PLX_CRYPTO_LOCAL_DEV=1 python3 -m operating.sealed_search.bench run --index <dir> \
        --dev-key-file <file> --questions q.json --vectors qv.npy --out result.json
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Mapping, Sequence

import numpy as np

STATEMENT_TIMEOUT_MS = 3000     # operating.search.core.STATEMENT_TIMEOUT_MS
DENSE_TIMEOUT_MS = 8000         # operating.search.core.DENSE_TIMEOUT_MS
LIMIT = 50                      # weights.json candidates_per_retriever
EF_SEARCH = 1000                # weights.json dense_ef_search


def _connect(dsn: str, timeout_ms: int = STATEMENT_TIMEOUT_MS) -> Any:
    import psycopg
    return psycopg.connect(dsn, autocommit=True, options=(
        f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms}"))


def questions(dsn: str, n: int, since: str) -> list[str]:
    with _connect(dsn, 60000) as conn:
        rows = conn.execute(
            """SELECT question FROM search.query_log
               WHERE at >= %s AND question IS NOT NULL AND btrim(question) <> ''
               GROUP BY question ORDER BY md5(question) LIMIT %s""", (since, n)).fetchall()
    return [r[0] for r in rows]


def embed(texts: Sequence[str], cache: str) -> np.ndarray:
    """bge-m3, normalised, as ``operating.search.models.LocalEmbedder`` embeds a question."""
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer("BAAI/bge-m3", cache_folder=cache, local_files_only=True)
    return model.encode(list(texts), batch_size=8, normalize_embeddings=True,
                        convert_to_numpy=True).astype(np.float32)


def overlap(a: Sequence[str], b: Sequence[str], k: int) -> float | None:
    """Share of ``a``'s top k that ``b``'s top k holds (None when ``a`` is empty)."""
    a, b = list(a)[:k], set(list(b)[:k])
    return None if not a else sum(1 for x in a if x in b) / len(a)


def pct(values: Sequence[float], q: float) -> float | None:
    return None if not values else round(float(np.percentile(values, q)), 1)


def scopes(index: Any) -> dict[str, dict[str, Any]]:
    """The owner (every unit, every marking), a broad restricted reader (every unit that is not
    a mailbox + the largest mailbox, no marking) and a one-mailbox reader (that mailbox only)."""
    units = list(index.manifest["units"])
    counts = np.bincount(index.doc_unit, minlength=len(units))
    mail = [i for i, k in enumerate(units) if k.startswith("mail:")]
    biggest = units[max(mail, key=lambda i: counts[i])]
    shared = [k for k in units if not k.startswith("mail:")]
    return {"owner": {"allowed": units, "held": list(index.manifest["markings"]), "kinds": None},
            "broad_restricted": {"allowed": shared + [biggest], "held": [], "kinds": None},
            "one_mailbox": {"allowed": [biggest], "held": [], "kinds": None}}


def exact_dense(index: Any, scope_masks: Mapping[str, np.ndarray], qv: np.ndarray, deep: int
                ) -> dict[str, list[list[tuple[str, float]]]]:
    """The exact nearest of every readable embedded chunk (cosine over every sealed halfvec
    row, opened segment by segment), shaped as the SQL retriever shapes its list."""
    qn = qv / np.linalg.norm(qv, axis=1, keepdims=True)
    best = {s: [(np.empty(0, np.int64), np.empty(0, np.float32)) for _ in qv] for s in scope_masks}
    for seg in index.segments:
        n = seg.meta["n_vec"]
        if not n:
            continue
        rows = seg.vectors.read(range(n))
        vec = np.frombuffer(b"".join(rows), dtype="<f2").reshape(n, index.dim).astype(np.float32)
        sims = (vec @ qn.T) / np.linalg.norm(vec, axis=1)[:, None]
        ids = np.arange(seg.vec_start, seg.vec_start + n)
        for s, readable in scope_masks.items():
            ok = readable[seg.vec_start:seg.vec_start + n]
            for qi in range(len(qv)):
                cs, ci = sims[ok, qi], ids[ok]
                if len(cs) > deep:
                    top = np.argpartition(-cs, deep - 1)[:deep]
                    cs, ci = cs[top], ci[top]
                pi, ps = best[s][qi]
                allv, alli = np.concatenate([ps, cs]), np.concatenate([pi, ci])
                if len(allv) > deep:
                    top = np.argpartition(-allv, deep - 1)[:deep]
                    allv, alli = allv[top], alli[top]
                best[s][qi] = (alli, allv)
    out: dict[str, list[list[tuple[str, float]]]] = {}
    for s in scope_masks:
        out[s] = [index._shape(index.vec_doc[ids], sims, LIMIT, deep) for ids, sims in best[s]]
    return out


def understandings(conn: Any, qs: Sequence[str]) -> list[Any]:
    """Each question's own logged understanding (intent, entities, rewrites), newest."""
    from operating.search.reader import as_query
    rows = {r[0]: r[1:] for r in conn.execute(
        """SELECT DISTINCT ON (question) question, intent, entities, rewrites
           FROM search.query_log WHERE question = ANY(%s) ORDER BY question, at DESC""",
        (list(qs),)).fetchall()}
    out = []
    for q in qs:
        intent, entities, rewrites = rows.get(q, (None, None, None))
        out.append(as_query({"question": q, "intent": intent, "entities": entities or [],
                             "rewrites": rewrites or []}, q))
    return out


def run(dsn: str, index: Any, qs: Sequence[str], qv: np.ndarray, reranks: Sequence[int],
        passes: int = 2, log=print) -> dict[str, Any]:
    from operating.search import codes
    from operating.search import retrievers as rt
    from operating.search.config import load_weights
    from operating.search.fusion import fuse
    weights = load_weights()
    model = index.embed_model
    conn = _connect(dsn)
    dense_conn = _connect(dsn, DENSE_TIMEOUT_MS)
    sc = scopes(index)
    masks = {name: index.scope_mask(s)[1] for name, s in sc.items()}
    queries = understandings(conn, qs)
    t = time.perf_counter()
    truth = exact_dense(index, masks, qv, LIMIT * 4)
    log(f"exact dense truth: {time.perf_counter() - t:.1f} s")
    per: list[dict[str, Any]] = []
    shared: dict[tuple, dict[str, list]] = {}
    for p in range(passes):
        for name, scope in sc.items():
            for qi, question in enumerate(qs):
                query = queries[qi]
                row: dict[str, Any] = {"pass": p, "scope": name, "q": qi}
                vec = [qv[qi].tolist()]
                t = time.perf_counter()
                try:
                    today_d = rt.dense(dense_conn, scope, vec, model, LIMIT,
                                       ef_search=EF_SEARCH, timeout_ms=DENSE_TIMEOUT_MS)
                    row["today_dense_ok"] = True
                except Exception as exc:   # a timed-out list is today's real outcome
                    today_d, row["today_dense_ok"] = [], False
                    row["today_dense_error"] = type(exc).__name__
                row["today_dense_ms"] = (time.perf_counter() - t) * 1000
                exact_ids = [c for c, _ in truth[name][qi]]
                for k in (10, 50):
                    row[f"dense_today_vs_exact@{k}"] = overlap(exact_ids, [c for c, _ in today_d], k)
                proto_d = {}
                for r in reranks:
                    t = time.perf_counter()
                    proto_d[r] = index.dense(scope, vec, model, LIMIT, rerank=r)
                    row[f"proto_dense_r{r}_ms"] = (time.perf_counter() - t) * 1000
                    got = [c for c, _ in proto_d[r]]
                    for k in (10, 50):
                        row[f"dense_r{r}_vs_today@{k}"] = overlap([c for c, _ in today_d], got, k)
                        row[f"dense_r{r}_vs_exact@{k}"] = overlap(exact_ids, got, k)
                t = time.perf_counter()
                try:
                    today_b = rt.bm25(conn, scope, [question], LIMIT)
                    row["today_bm25_ok"] = True
                except Exception as exc:
                    today_b, row["today_bm25_ok"] = [], False
                    row["today_bm25_error"] = type(exc).__name__
                row["today_bm25_ms"] = (time.perf_counter() - t) * 1000
                t = time.perf_counter()
                terms = rt.words([question])
                lex = rt._lexemes(conn, terms, codes.lexeme_texts([question])) if terms else []
                proto_b = index.bm25(scope, lex, LIMIT)
                row["proto_bm25_ms"] = (time.perf_counter() - t) * 1000
                tb, pb = [c for c, _ in today_b], [c for c, _ in proto_b]
                for k in (10, 50):
                    row[f"bm25_vs_today@{k}"] = overlap(tb, pb, k)
                    row[f"bm25_today_in_proto@{k}"] = overlap(tb[:k], pb, LIMIT)
                if p == 0 and tb:
                    # where the exact ranking puts today's top 10 (a row it cannot score at all
                    # would be a defect: counted as missing)
                    ranked = [c for c, _ in index.bm25(scope, lex, 100000)]
                    pos = {c: i for i, c in enumerate(ranked)}
                    ranks = [pos.get(c) for c in tb[:10]]
                    row["bm25_today_top10_exact_rank"] = [r if r is not None else -1 for r in ranks]
                key = (name, qi)
                if key not in shared:   # the lists both arms share (no text index involved)
                    shared[key] = {}
                    try:
                        shared[key]["exact_id"] = rt.exact(conn, scope, query.resolved_ids(),
                                                           query.code_tokens(), LIMIT)
                    except Exception as exc:
                        shared[key]["exact_id"] = []
                        row["exact_error"] = type(exc).__name__
                    try:
                        shared[key]["fuzzy"] = rt.fuzzy(conn, scope, query.question, LIMIT)
                    except Exception as exc:
                        shared[key]["fuzzy"] = []
                        row["fuzzy_error"] = type(exc).__name__
                intent = weights.for_intent(query.intent)
                common = {k: v for k, v in shared[key].items() if v}
                today_f = fuse({**common, "bm25": today_b, "dense": today_d}, intent,
                               weights.fusion, weights.rrf_k)
                r_main = max(reranks) if 4000 not in reranks else 4000
                proto_f = fuse({**common, "bm25": proto_b, "dense": proto_d[r_main]}, intent,
                               weights.fusion, weights.rrf_k)
                tf, pf = [c for c, _ in today_f], [c for c, _ in proto_f]
                for k in (10, 20, 50):
                    row[f"fused_vs_today@{k}"] = overlap(tf, pf, k)
                per.append(row)
            log(f"pass {p} scope {name}: {len(qs)} questions")
    conn.close()
    dense_conn.close()
    return {"per_question": per, "summary": summarise(per, reranks, passes - 1)}


def summarise(per: Sequence[Mapping[str, Any]], reranks: Sequence[int], p: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for scope in sorted({r["scope"] for r in per}):
        rows = [r for r in per if r["scope"] == scope and r["pass"] == p]
        s: dict[str, Any] = {"questions": len(rows)}
        for key in sorted({k for r in rows for k in r if "@" in k and k != "bm25_today_top10_exact_rank"}):
            vals = [r[key] for r in rows if r.get(key) is not None]
            s[key] = {"mean": round(float(np.mean(vals)), 3) if vals else None,
                      "identical": sum(1 for v in vals if v >= 0.999), "of": len(vals)}
        for key in sorted({k for r in rows for k in r if k.endswith("_ms")}):
            vals = [r[key] for r in rows]
            s[key] = {"p50": pct(vals, 50), "p90": pct(vals, 90)}
        ranks = [x for r in per if r["scope"] == scope and r["pass"] == 0
                 for x in r.get("bm25_today_top10_exact_rank", [])]
        if ranks:
            s["bm25_today_top10_exact_rank"] = {
                "top10": sum(1 for x in ranks if 0 <= x < 10),
                "11_50": sum(1 for x in ranks if 10 <= x < 50),
                "51_up": sum(1 for x in ranks if x >= 50), "missing": ranks.count(-1),
                "of": len(ranks)}
        s["today_dense_failed"] = sum(1 for r in rows if not r["today_dense_ok"])
        s["today_bm25_failed"] = sum(1 for r in rows if not r["today_bm25_ok"])
        out[scope] = s
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("questions")
    a.add_argument("--out", required=True)
    a.add_argument("--n", type=int, default=60)
    a.add_argument("--since", default="2026-11-10")
    b = sub.add_parser("embed")
    b.add_argument("--questions", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--cache", default=os.path.expanduser("~/plx-embed/hf/hub"))
    c = sub.add_parser("run")
    c.add_argument("--index", required=True)
    c.add_argument("--dev-key-file", required=True)
    c.add_argument("--questions", required=True)
    c.add_argument("--vectors", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--rerank", default="4000,8000")
    c.add_argument("--passes", type=int, default=2)
    e = sub.add_parser("fuzzy")
    e.add_argument("--index", required=True)
    e.add_argument("--dev-key-file", required=True)
    e.add_argument("--questions", required=True)
    w = sub.add_parser("warm")
    for name in ("--index", "--dev-key-file", "--questions", "--vectors", "--out"):
        w.add_argument(name, required=True)
    w.add_argument("--rounds", type=int, default=3)
    d = sub.add_parser("bm25modes")
    d.add_argument("--index", required=True)
    d.add_argument("--dev-key-file", required=True)
    d.add_argument("--questions", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "fuzzy":
        from operating.sealed_search.build import keyring_for
        from operating.sealed_search.index import SealedIndex
        index = SealedIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
        fuzzy_compare(os.environ["DSN"], index, json.loads(Path(args.questions).read_text()),
                      log=lambda m: print(m, flush=True))
        return 0
    if args.cmd == "warm":
        from operating.sealed_search.build import keyring_for
        from operating.sealed_search.index import SealedIndex
        index = SealedIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
        res = warm(os.environ["DSN"], index, json.loads(Path(args.questions).read_text()),
                   np.load(args.vectors), args.rounds, log=lambda m: print(m, flush=True))
        Path(args.out).write_text(json.dumps(res, indent=1))
        print(json.dumps({k: v["all"] for k, v in res.items() if k != "failed"}, indent=0))
        return 0
    if args.cmd == "bm25modes":
        from operating.sealed_search.build import keyring_for
        from operating.sealed_search.index import SealedIndex
        index = SealedIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
        bm25_modes(os.environ["DSN"], index, json.loads(Path(args.questions).read_text()),
                   log=lambda m: print(m, flush=True))
        return 0
    if args.cmd == "questions":
        qs = questions(os.environ["DSN"], args.n, args.since)
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(qs, f)
        print(f"{len(qs)} questions")
        return 0
    if args.cmd == "embed":
        qs = json.loads(Path(args.questions).read_text())
        np.save(args.out, embed(qs, args.cache))
        print(f"{len(qs)} vectors")
        return 0
    from operating.sealed_search.build import keyring_for
    from operating.sealed_search.index import SealedIndex
    t = time.perf_counter()
    index = SealedIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
    print(f"loaded in {time.perf_counter() - t:.1f} s; memory {index.memory()}", flush=True)
    qs = json.loads(Path(args.questions).read_text())
    qv = np.load(args.vectors)
    result = run(os.environ["DSN"], index, qs, qv,
                 [int(x) for x in args.rerank.split(",")], args.passes,
                 log=lambda m: print(m, flush=True))
    result["load_seconds"] = round(index.load_seconds, 1)
    result["memory"] = index.memory()
    Path(args.out).write_text(json.dumps(result, indent=1))
    print(json.dumps(result["summary"], indent=1))
    return 0



def warm(dsn: str, index: Any, qs: Sequence[str], qv: np.ndarray, rounds: int = 3,
         log=print) -> dict[str, Any]:
    """Warm against warm: a warm-up round (not counted) then ``rounds`` rounds; in each, every
    question x reader runs today's SQL list and the sealed one back to back, the order
    alternating per question, for the meaning, word (BM25), typo (fuzzy) and entity lists, and
    the sealed meaning list with one row per near-identical group against two ("groups").
    ms p50 / p90 per cell over the counted rounds and per round."""
    from operating.search import codes
    from operating.search import retrievers as rt
    from operating.sealed_search.entities import WORD_THRESHOLD, EntityIndex
    from operating.sealed_search.entity_probe import M_SQL, VIS
    conn, dense_conn = _connect(dsn), _connect(dsn, DENSE_TIMEOUT_MS)
    econn = _connect(dsn, 60000)
    econn.execute(f"SET pg_trgm.word_similarity_threshold = {WORD_THRESHOLD}")
    erows = econn.execute("SELECT entity_id, type, normalized, alias, audience_key, markings "
                          "FROM search.entities").fetchall()
    emarks = sorted({m for r in erows for m in (r[5] or [])})
    entities = EntityIndex(erows, emarks)
    model = index.embed_model
    times: dict[str, list[list[float]]] = {}
    failed: dict[str, int] = {}

    def timed(cell: str, rnd: int, call: Any) -> None:
        t = time.perf_counter()
        try:
            call()
        except Exception as exc:   # a failed SQL list is today's outcome: counted, said
            failed[cell] = failed.get(cell, 0) + 1
            log(f"{cell}: {type(exc).__name__}")
        if rnd > 0:
            times.setdefault(cell, [[] for _ in range(rounds)])[rnd - 1].append(
                (time.perf_counter() - t) * 1000)

    sc = scopes(index)
    for rnd in range(rounds + 1):
        for name, scope in sc.items():
            ok = entities.visible(scope["allowed"], scope["held"])
            for qi, question in enumerate(qs):
                vec = [qv[qi].tolist()]
                terms = rt.words([question])
                lex = rt._lexemes(conn, terms, codes.lexeme_texts([question])) if terms else []
                fz = [w for w in terms if len(w) >= 4 and w.isalpha()][:8]
                ew = [w for w in terms if len(w) >= 3]
                eterms = list(dict.fromkeys(ew + [a + " " + b for a, b in zip(ew, ew[1:])]))
                upper = sorted({w.upper() for w in ew})
                pairs = [
                    ("dense", lambda: rt.dense(dense_conn, scope, vec, model, LIMIT,
                                               ef_search=EF_SEARCH, timeout_ms=DENSE_TIMEOUT_MS),
                     lambda: index.dense(scope, vec, model, LIMIT)),
                    ("bm25", lambda: rt.bm25(conn, scope, [question], LIMIT),
                     lambda: index.bm25(scope, lex, LIMIT)),
                    ("fuzzy", lambda: rt.fuzzy(conn, scope, question, LIMIT),
                     lambda: index.fuzzy_terms(scope, fz, LIMIT) if fz else []),
                ]
                if eterms:
                    pairs.append(("entity", lambda: econn.execute(M_SQL.format(vis=VIS), {
                        "terms": eterms, "upper": upper, "allowed": list(scope["allowed"]),
                        "held": list(scope["held"])}).fetchall(),
                        lambda: entities.match(eterms, ok, alias_forms=upper)))
                # the meaning list with two rows per near-identical group against one
                pairs.append(("groups", lambda: index.dense(scope, vec, model, LIMIT,
                                                            group_cap=2),
                              lambda: index.dense(scope, vec, model, LIMIT, group_cap=1)))
                for cell, today, sealed in pairs:
                    names = ("two", "one") if cell == "groups" else ("today", "sealed")
                    order = ((names[0], today), (names[1], sealed))
                    for arm, call in (order if qi % 2 == rnd % 2 else order[::-1]):
                        timed(f"{cell}/{name}/{arm}", rnd, call)
            log(f"round {rnd} {name}")
    for c in (conn, dense_conn, econn):
        c.close()
    out: dict[str, Any] = {"failed": failed}
    for cell, per in sorted(times.items()):
        flat = [x for r in per for x in r]
        out[cell] = {"all": [pct(flat, 50), pct(flat, 90)],
                     "rounds": [[pct(r, 50), pct(r, 90)] for r in per]}
    return out


def bm25_modes(dsn: str, index: Any, qs: Sequence[str], log=print) -> dict[str, Any]:
    """Today's BM25 list against the sealed index's two modes (overlap and time), all readers."""
    from operating.search import codes
    from operating.search import retrievers as rt
    conn = _connect(dsn)
    out: dict[str, Any] = {}
    for name, scope in scopes(index).items():
        rows = []
        for q in qs:
            try:
                t = time.perf_counter()
                today = [c for c, _ in rt.bm25(conn, scope, [q], LIMIT)]
                today_ms = (time.perf_counter() - t) * 1000
            except Exception:
                continue
            terms = rt.words([q])
            lex = rt._lexemes(conn, terms, codes.lexeme_texts([q])) if terms else []
            row = {"sql_ms": today_ms}
            for mode in ("today", "exact"):
                t = time.perf_counter()
                got = [c for c, _ in index.bm25(scope, lex, LIMIT, mode=mode)]
                row[f"{mode}_ms"] = (time.perf_counter() - t) * 1000
                for k in (10, 50):
                    row[f"{mode}@{k}"] = overlap(today, got, k)
            rows.append(row)
        s: dict[str, Any] = {"questions": len(rows)}
        for key in rows[0]:
            vals = [r[key] for r in rows if r[key] is not None]
            if key.endswith("_ms"):
                s[key] = [pct(vals, 50), pct(vals, 90)]
            else:
                s[key] = {"mean": round(float(np.mean(vals)), 3),
                          "identical": sum(v >= 0.999 for v in vals), "of": len(vals)}
        out[name] = s
        log(f"{name}: {json.dumps(s)}")
    conn.close()
    return out


def fuzzy_compare(dsn: str, index: Any, qs: Sequence[str], log=print) -> dict[str, Any]:
    """Today's fuzzy list (SQL, the API's 3 s statement limit) against the sealed one: the same
    ranked chunk ids or not, and the time of each. Real questions, and the same questions with
    one letter of one word changed (a typo; derived, said so)."""
    import random
    from operating.search import retrievers as rt
    rng = random.Random(1130)
    typo = []
    for q in qs:
        ws = [w for w in rt.words([q]) if len(w) >= 4 and w.isalpha()]
        if not ws:
            continue
        w = ws[0]
        i = rng.randrange(len(w))
        typo.append(q.replace(w, w[:i] + rng.choice("aeiorstn") + w[i + 1:], 1))
    conn = _connect(dsn)
    out: dict[str, Any] = {}
    for label, queries in (("real", qs), ("typo", typo)):
        for name, scope in scopes(index).items():
            rows = []
            for p in range(2):
                for q in queries:
                    t = time.perf_counter()
                    try:
                        today = rt.fuzzy(conn, scope, q, LIMIT)
                        ok = True
                    except Exception:
                        today, ok = [], False
                    sql_ms = (time.perf_counter() - t) * 1000
                    t = time.perf_counter()
                    terms = [w for w in rt.words([q]) if len(w) >= 4 and w.isalpha()][:8]
                    got = index.fuzzy_terms(scope, terms, LIMIT) if terms else []
                    mem_ms = (time.perf_counter() - t) * 1000
                    if p == 1:
                        rows.append({"ok": ok, "n": len(today), "sql_ms": sql_ms,
                                     "mem_ms": mem_ms,
                                     "same": [c for c, _ in today] == [c for c, _ in got],
                                     "same_set": {c for c, _ in today} == {c for c, _ in got}})
            s = {"queries": len(rows), "today_failed": sum(not r["ok"] for r in rows),
                 "nonempty": sum(1 for r in rows if r["n"]),
                 "same_order": sum(r["same"] for r in rows if r["ok"]),
                 "same_set": sum(r["same_set"] for r in rows if r["ok"]),
                 "sql_ms": [pct([r["sql_ms"] for r in rows], q) for q in (50, 90)],
                 "mem_ms": [pct([r["mem_ms"] for r in rows], q) for q in (50, 90)]}
            out[f"{label}/{name}"] = s
            log(f"{label}/{name}: {json.dumps(s)}")
    conn.close()
    return out


if __name__ == "__main__":
    sys.exit(main())
