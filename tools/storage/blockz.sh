#!/bin/bash
# per-block zstd ratio of standby relation segments (read-only; benchmark mode compresses the file
# as independent blocks of the given size). Input lines: relation|base/16385/<filenode>[.n]
D=~/plx-ai/pgdata; OUT=~/plx-ai/syr-blockz; mkdir -p $OUT; : > $OUT/results.tsv
one() {
  rel=${1%%|*}; f=${1##*|}; p=$D/$f
  [ -f "$p" ] || { echo -e "$rel\t$f\tmissing" >> $OUT/results.tsv; return; }
  sz=$(stat -c %s "$p")
  for lvl in 3; do for bs in 8K 16K 32K 128K; do
    r=$(nice -n 19 ionice -c3 zstd -q -b$lvl -B$bs -i0 "$p" 2>&1 | tr '\r' '\n' | grep -E "\([0-9.]+\)" | tail -1 | grep -oE "\(([0-9.]+)\)" | tr -d '()')
    echo -e "$rel\t$f\t$sz\tzstd-$lvl\t$bs\t$r" >> $OUT/results.tsv
  done; done
}
export -f one; export D OUT
cat ~/plx-ai/syr-blockz/segs.txt | xargs -P 6 -I{} bash -c 'one "{}"'
echo DONE >> $OUT/results.tsv
