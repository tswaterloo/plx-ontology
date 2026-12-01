"""What one sealed process holds, measured as resident memory: the chunk index (with the fuzzy
header data), entity names, ILIKE candidates; the comms word index on its own (``--words``)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time


def rss_mb() -> int:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    return 0


def main(argv=None) -> int:
    import argparse
    import psycopg
    from operating.sealed_search.build import keyring_for
    ap = argparse.ArgumentParser()
    ap.add_argument("--index")
    ap.add_argument("--words")
    ap.add_argument("--aux")
    ap.add_argument("--dev-key-file", required=True)
    args = ap.parse_args(argv)
    out = {"start_mb": rss_mb()}
    if args.words:
        from operating.sealed_search.wordindex import WordIndex
        t = time.perf_counter()
        w = WordIndex.load(Path(args.words), keyring_for(Path(args.words), args.dev_key_file))
        out.update(words_load_s=round(time.perf_counter() - t, 1), words_bytes=w.nbytes(),
                   after_words_mb=rss_mb())
    if args.index:
        from operating.sealed_search import aux as aux_mod
        from operating.sealed_search.index import SealedIndex
        from operating.sealed_search.server import release_free_heap
        import gc
        t = time.perf_counter()
        idx = SealedIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
        out.update(index_load_s=round(time.perf_counter() - t, 1), index_bytes=idx.memory())
        gc.collect()
        release_free_heap()
        out["after_index_mb"] = rss_mb()
        if args.aux:
            t = time.perf_counter()
            ents, cands = aux_mod.load(Path(args.aux), keyring_for(Path(args.aux),
                                                                   args.dev_key_file))
            gc.collect()
            release_free_heap()
            out.update(aux_load_s=round(time.perf_counter() - t, 1),
                       entity_bytes=ents.nbytes(), candidate_bytes=cands.nbytes(),
                       after_aux_mb=rss_mb())
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
