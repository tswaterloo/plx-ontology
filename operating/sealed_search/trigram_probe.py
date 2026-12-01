"""Check ``trigram`` against Postgres on real rows: trigram sets of headers (``show_trgm``),
``word_similarity`` of real question words (as typed and with one letter changed, a typo) to
real chunk headers, and ``similarity`` of the same words to real entity names. Prints counts
of equal / different values only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import random
import sys

from operating.sealed_search import trigram


def main() -> int:
    import psycopg
    from operating.search import retrievers as rt
    conn = psycopg.connect(os.environ["DSN"], autocommit=True,
                           options="-c default_transaction_read_only=on")
    qs = json.loads(Path(sys.argv[1]).read_text())
    rng = random.Random(7)
    terms = sorted({t for q in qs for t in rt.words([q]) if len(t) >= 4 and t.isalpha()})
    typos = []
    for t in terms:
        i = rng.randrange(len(t))
        typos.append(t[:i] + rng.choice("aeiorstn") + t[i + 1:])
    terms = terms + typos
    headers = [r[0] for r in conn.execute(
        "SELECT header FROM search.chunks TABLESAMPLE SYSTEM (0.02) REPEATABLE (5) LIMIT 1500")]
    names = [r[0] for r in conn.execute(
        "SELECT normalized FROM search.entities TABLESAMPLE SYSTEM (1) REPEATABLE (5) "
        "WHERE normalized IS NOT NULL LIMIT 1500")]
    out = {"terms": len(terms), "headers": len(headers), "names": len(names)}
    # trigram sets (ASCII headers exact; multi-byte trigrams are CRCs in Postgres)
    same = diff = skipped = 0
    for h in headers:
        if not h.isascii():
            skipped += 1
            continue
        pg = set(conn.execute("SELECT unnest(show_trgm(%s))", (h,)).fetchone() and
                 [r[0] for r in conn.execute("SELECT unnest(show_trgm(%s))", (h,))])
        mine = {g for g in trigram.trigram_set(h)}
        same += pg == mine
        diff += pg != mine
    out["trigram_sets"] = {"same": same, "different": diff, "non_ascii_skipped": skipped}
    pairs = [(rng.choice(terms), rng.choice(headers)) for _ in range(20000)]
    # bias half the pairs to headers that share trigrams, where the value is not 0
    pg_vals = conn.execute(
        "SELECT word_similarity(t, h)::float8 FROM unnest(%s::text[], %s::text[]) u(t, h)",
        ([p[0] for p in pairs], [p[1] for p in pairs])).fetchall()
    eq = ne = nonzero = above = 0
    worst = 0.0
    for (t, h), (v,) in zip(pairs, pg_vals):
        mine = trigram.word_similarity(t, h)
        nonzero += v > 0
        above += v >= 0.5
        if abs(mine - v) < 1e-6:
            eq += 1
        else:
            ne += 1
            worst = max(worst, abs(mine - v))
    out["word_similarity"] = {"pairs": len(pairs), "equal": eq, "different": ne,
                              "nonzero": nonzero, "at_or_above_0.5": above, "max_diff": worst}
    npairs = [(rng.choice(terms), rng.choice(names)) for _ in range(20000)]
    pg_vals = conn.execute(
        "SELECT similarity(t, h)::float8, word_similarity(t, h)::float8 "
        "FROM unnest(%s::text[], %s::text[]) u(t, h)",
        ([p[0] for p in npairs], [p[1] for p in npairs])).fetchall()
    strict_pg = conn.execute(
        "SELECT strict_word_similarity(t, h)::float8 FROM unnest(%s::text[], %s::text[]) u(t, h)",
        ([p[0] for p in pairs], [p[1] for p in pairs])).fetchall()
    out["strict_word_similarity_headers"] = {
        "equal": sum(abs(trigram.word_similarity(t, h, strict=True) - v) < 1e-6
                     for (t, h), (v,) in zip(pairs, strict_pg)), "pairs": len(pairs)}
    eq = ne = weq = wne = nz = 0
    for (t, h), (v, w) in zip(npairs, pg_vals):
        nz += v > 0
        eq += abs(trigram.similarity(t, h) - v) < 1e-6
        ne += abs(trigram.similarity(t, h) - v) >= 1e-6
        weq += abs(trigram.word_similarity(t, h) - w) < 1e-6
        wne += abs(trigram.word_similarity(t, h) - w) >= 1e-6
    out["names"] = {"pairs": len(npairs), "similarity_equal": eq, "similarity_different": ne,
                    "word_similarity_equal": weq, "word_similarity_different": wne,
                    "similarity_nonzero": nz}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
