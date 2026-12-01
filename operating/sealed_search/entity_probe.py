"""``entities.EntityIndex`` against Postgres on the real ``search.entities``: the matching rows
(term, entity, arm, word and strict word similarity) of the entity lookup for the words and
word pairs of real questions, for the owner and a restricted reader; equal sets and the time
of each. Aggregates only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import numpy as np

from operating.sealed_search.entities import WORD_THRESHOLD, EntityIndex

M_SQL = """
SELECT q.term, e.entity_id, (e.normalized = q.term), word_similarity(q.term, e.normalized)::float8,
       strict_word_similarity(q.term, e.normalized)::float8, 'name'
FROM unnest(%(terms)s::text[]) AS q(term) JOIN search.entities e ON q.term <%% e.normalized
WHERE {vis}
UNION ALL
SELECT q.term, e.entity_id, false, word_similarity(q.term, search.alias_text(e.alias))::float8,
       strict_word_similarity(q.term, search.alias_text(e.alias))::float8, 'alias'
FROM unnest(%(terms)s::text[]) AS q(term) JOIN search.entities e
  ON q.term <%% search.alias_text(e.alias)
WHERE {vis}
UNION ALL
SELECT 'alias', e.entity_id, true, 1.0, 1.0, 'exact' FROM search.entities e
WHERE e.alias && %(upper)s::text[] AND {vis}"""
VIS = "(e.audience_key = ANY(%(allowed)s::text[]) AND e.markings <@ %(held)s::text[])"


def key(rows):
    return {(t, e, a, bool(x), round(float(w), 6), round(float(s), 6)) for t, e, x, w, s, a in rows}


def main() -> int:
    import psycopg
    from operating.search import retrievers as rt
    conn = psycopg.connect(os.environ["DSN"], autocommit=True,
                           options="-c default_transaction_read_only=on")
    conn.execute(f"SET pg_trgm.word_similarity_threshold = {WORD_THRESHOLD}")
    t = time.perf_counter()
    rows = conn.execute("SELECT entity_id, type, normalized, alias, audience_key, markings "
                        "FROM search.entities").fetchall()
    markings = ["finance", "l5", "pii", "purchasing_prices", "quality_controlled"]
    index = EntityIndex(rows, markings)
    build_s = time.perf_counter() - t
    qs = json.loads(Path(sys.argv[1]).read_text())
    units = sorted({r[4] for r in rows})
    mail = sorted(u for u in units if u.startswith("mail:"))
    scopes = {"owner": (units, markings),
              "restricted": ([u for u in units if not u.startswith("mail:")] + mail[:1], [])}
    out = {"entities": len(rows), "build_s": round(build_s, 1)}
    for name, (allowed, held) in scopes.items():
        ok = index.visible(allowed, held)
        same = 0
        sql_ms, mem_ms, sizes = [], [], []
        for q in qs:
            ws = [w for w in rt.words([q]) if len(w) >= 3]
            terms = list(dict.fromkeys(ws + [a + " " + b for a, b in zip(ws, ws[1:])]))
            if not terms:
                continue
            upper = sorted({w.upper() for w in ws})
            t = time.perf_counter()
            got_sql = conn.execute(M_SQL.format(vis=VIS), {"terms": terms, "upper": upper,
                                                           "allowed": allowed, "held": held}
                                   ).fetchall()
            sql_ms.append((time.perf_counter() - t) * 1000)
            t = time.perf_counter()
            got_mem = index.match(terms, ok, alias_forms=upper)
            mem_ms.append((time.perf_counter() - t) * 1000)
            same += key(got_sql) == key(got_mem)
            sizes.append(len(got_sql))
        out[name] = {"questions": len(sql_ms), "identical": same,
                     "rows_p50": float(np.percentile(sizes, 50)),
                     "sql_ms": [round(float(np.percentile(sql_ms, p)), 1) for p in (50, 90)],
                     "mem_ms": [round(float(np.percentile(mem_ms, p)), 1) for p in (50, 90)]}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
