#!/usr/bin/env python3
"""compare.py A.v.json B.v.json : is release B better than release A, or is the difference noise?

Paired by item: d_i = B's pass rate on item i minus A's (each over that release's runs). The test is an
exact sign-flip permutation over items (random flips above 20 items): under "no difference" each d_i is
as likely to be -d_i. Reports the mean scores, the difference and its two-sided p-value. One run per side
is allowed but the verdict then says so: a single run cannot separate a real change from run-to-run flips."""
import itertools, json, random, sys
sys.path.insert(0, __import__("os").path.dirname(__file__))
from score import load, passed, undecided

def rates(path):
    runs = load([path]); ids = sorted({i for r in runs.values() for i in r})
    return {i: sum(passed(vs[i]) for vs in runs.values() if i in vs) / max(1, sum(1 for vs in runs.values() if i in vs)) for i in ids}, len(runs)

a, ka = rates(sys.argv[1]); b, kb = rates(sys.argv[2])
for side, path in (("A", sys.argv[1]), ("B", sys.argv[2])):
    u = sum(undecided(v) for vs in load([path]).values() for v in vs.values())
    if u:
        print(f"NOTE: {u} undecidable grading(s) on {side}: counted as not passed")
ids = sorted(set(a) | set(b))
only_a, only_b = sorted(set(a) - set(b)), sorted(set(b) - set(a))
if only_a or only_b:
    print(f"WARNING: {len(only_a)} item(s) only in A ({' '.join(only_a)}), {len(only_b)} only in B ({' '.join(only_b)}): counted as failed on the side that lacks them")
a = {i: a.get(i, 0.0) for i in ids}; b = {i: b.get(i, 0.0) for i in ids}
d = [b[i] - a[i] for i in ids]; obs = sum(d)
nz = [x for x in d if x != 0]
if len(nz) <= 20:
    hits = total = 0
    for signs in itertools.product((1, -1), repeat=len(nz)):
        total += 1; hits += abs(sum(s * x for s, x in zip(signs, nz))) >= abs(obs) - 1e-12
else:
    rng = random.Random(1); total = 20000
    hits = 1 + sum(abs(sum(rng.choice((1, -1)) * x for x in nz)) >= abs(obs) - 1e-12 for _ in range(total)); total += 1
p = hits / total
print(f"A: mean {sum(a[i] for i in ids):.2f}/{len(ids)} over {ka} run(s)   B: mean {sum(b[i] for i in ids):.2f}/{len(ids)} over {kb} run(s)")
print(f"B - A = {obs:+.2f} items   two-sided p = {p:.3f}   items that moved: up {sum(x > 0 for x in d)}, down {sum(x < 0 for x in d)}, same {sum(x == 0 for x in d)}")
verdict = "B is better than A" if p < 0.05 and obs > 0 else "B is worse than A" if p < 0.05 and obs < 0 else "NOT distinguishable from run-to-run noise"
print("VERDICT: " + verdict + ("" if min(ka, kb) >= 3 else f"   (only {min(ka, kb)} run(s) on a side: run at least 3 before trusting either direction)"))
big = [(i, a[i], b[i]) for i in ids if abs(b[i] - a[i]) >= 0.66]
if big and "--ids" in sys.argv:
    print("moved by 2/3 or more: " + " ".join(f"{i}({x:.2f}->{y:.2f})" for i, x, y in big))
