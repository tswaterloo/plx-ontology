import sys, collections, re
sizes = {l.split('|')[0]: int(l.split('|')[2]) for l in open('/data/scratch/storage-year-1216/segs_rel.txt')}
res = collections.defaultdict(lambda: collections.defaultdict(list))
for l in open(sys.argv[1]):
    f = l.rstrip('\n').split('\t')
    if len(f) < 6 or not f[5]:
        continue
    res[f[0]][f[4]].append(float(f[5]))
bss = ['8K', '16K', '32K', '128K']
tot = {b: 0.0 for b in bss}; raw = 0
print(f"{'relation':55s} {'GB':>6s} " + ' '.join(f'{b:>6s}' for b in bss) + '   (zstd-3 ratio; compressed GB at 16K)')
for rel, size in sorted(sizes.items(), key=lambda kv: -kv[1]):
    if rel not in res: continue
    r = {b: sum(res[rel][b]) / len(res[rel][b]) for b in bss if res[rel][b]}
    if len(r) < 4: continue
    raw += size
    for b in bss: tot[b] += size / r[b]
    print(f"{rel:55s} {size/1e9:6.1f} " + ' '.join(f'{r[b]:6.2f}' for b in bss) + f"   {size/r['16K']/1e9:6.1f}")
print(f"\nmeasured {raw/1e9:.1f} GB ->", ', '.join(f"{b}: {tot[b]/1e9:.1f} GB ({raw/tot[b]:.2f}x)" for b in bss))
