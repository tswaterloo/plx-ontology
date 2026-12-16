#!/usr/bin/env python3
"""Measure ``operating.id_numbers`` on real text (data first): how many search chunks and
Teams messages hold a number it masks, per kind and per source kind, and examples of what it
masks and what it leaves near a label, with EVERY digit shown as ``#`` (no number leaves the
run). Read-only; runs on a Spark against its standby:

    deploy/spark/spark_run.sh --host sb4ec -- python3 tools/id_numbers_measure.py --percent 0.5

``--percent``: the share of each table read (TABLESAMPLE SYSTEM, a measurement sample, said in
the output with its n).
"""
from __future__ import annotations

import argparse
import collections
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from operating import id_numbers as idn  # noqa: E402 (``--rules`` replaces it)

_DIGIT = re.compile(r"\d")


def hidden(text: str) -> str:
    return _DIGIT.sub("#", " ".join(text.split()))


def window(text: str, start: int, end: int, pad: int = 70) -> str:
    return hidden(text[max(0, start - pad):start]) + " [[" + hidden(text[start:end]) + "]] " \
        + hidden(text[end:end + pad])


def scan(rows, out, examples, missed, kind_of):
    for kind, text in rows:
        if not isinstance(text, str):
            continue
        out["texts"][kind_of(kind)] += 1
        spans = idn._spans(text) if idn.might_hold(text) else []
        for start, end, shown in spans:
            what = ("sin" if shown.startswith("•••-") else "iban" if shown[:2].isalpha()
                    else "account")
            out[what][kind_of(kind)] += 1
            examples[what].append(window(text, start, end))
        # near a label, left as it is: what the rule may miss
        for label, name in ((idn._SIN_LABEL, "sin_label"), (idn._BANK_WORD, "bank_word")):
            for m in label.finditer(text):
                if name == "bank_word" and m.group(0).lower() in ("deposit", "wire"):
                    continue
                if any(s - 120 <= m.start() <= e + 120 for s, e, _ in spans):
                    continue
                near = text[m.start():m.end() + 80]
                if re.search(r"\d{5,}", near.replace(" ", "").replace("-", "")):
                    missed[name].append(window(text, m.start(), m.end(), 80))
                break


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--percent", type=float, default=0.5)
    ap.add_argument("--examples", type=int, default=40)
    ap.add_argument("--dsn", default="postgresql:///plx")
    ap.add_argument("--seed", type=int, default=1214,
                    help="TABLESAMPLE ... REPEATABLE: the same rows for a before/after pair")
    ap.add_argument("--rules", type=Path,
                    help="an id_numbers.py to measure instead (the rules before a change)")
    args = ap.parse_args(argv)
    if args.rules:
        import importlib.util
        global idn
        spec = importlib.util.spec_from_file_location("id_numbers_before", args.rules)
        idn = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(idn)
    import psycopg
    out = collections.defaultdict(collections.Counter)
    examples = collections.defaultdict(list)
    missed = collections.defaultdict(list)
    with psycopg.connect(args.dsn) as conn:
        conn.execute("SET statement_timeout = 0")
        for sql, kind_of in (
                (f"SELECT kind, body FROM search.chunks TABLESAMPLE SYSTEM ({args.percent}) "
                 f"REPEATABLE ({args.seed})",
                 lambda k: k),
                (f"SELECT 'teams', said FROM biz.teams_messages TABLESAMPLE SYSTEM "
                 f"({min(100.0, args.percent * 10)}) REPEATABLE ({args.seed})", lambda k: k)):
            with conn.cursor(name="m") as cur:
                cur.itersize = 5000
                cur.execute(sql)
                scan(cur, out, examples, missed, kind_of)
            conn.commit()
    rnd = random.Random(1214)
    report = {
        "texts_read": dict(out["texts"]),
        "masked": {k: dict(out[k]) for k in ("sin", "iban", "account")},
        "examples": {k: rnd.sample(v, min(args.examples, len(v))) for k, v in examples.items()},
        "examples_total": {k: len(v) for k, v in examples.items()},
        "left_near_label": {k: rnd.sample(v, min(args.examples, len(v)))
                            for k, v in missed.items()},
        "left_near_label_total": {k: len(v) for k, v in missed.items()},
        "rules": str(args.rules or "operating/id_numbers.py"),
        "sample": f"TABLESAMPLE SYSTEM {args.percent}% REPEATABLE {args.seed} of search.chunks, "
                  f"{min(100.0, args.percent * 10)}% of biz.teams_messages",
    }
    json.dump(report, sys.stdout, indent=1, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
