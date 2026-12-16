#!/usr/bin/env python3
"""Page and Ask-tool time before and after the record door (security plan v4 part B: "measure
page and Ask time before and after; nothing slower switches on").

For each store the door now guards, the same read is timed with ``PLX_RECORD_SEAL`` off (the
store as today) and on (the same rows sealed, opened through the local door with the interim
key, in process: what runs on the box until the Lambda exists; a Lambda adds its network round
trip per request, not measured here):

* notes: the real notebook copy (``--notebook``), ``all()`` (the Notes page and ``plx.notes``);
* Ask history: a work log with the LIVE log's shape (``--shape``: per reader the number of
  Asks and each one's question and kept-answer length, from tools; no text), the text made
  up to those lengths: ``chats`` (the sidebar), ``asks_matching`` (``plx.history``, a word
  search: the reader's own and the owner's over everyone), ``ask_detail`` (reopening one);
* kept answers: 40 pinned tile answers of a reader (``pinned``, the Home tiles).

Each read runs ``--runs`` times after one warm-up; p50 and p90 in ms, and the door requests
and the bytes opened. Read-only on its inputs (copies into a temp dir). Run on a Spark:

    deploy/spark/spark_run.sh --host sb4ec --state copy --state-stale-ok --ship <shape.json> -- \\
        python3 tools/record_door_bench.py --notebook /data/plx-state/notebook/notebook.sqlite \\
        --shape <shape.json>
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import shutil
import statistics
import sys
import time
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def timed(fn, runs: int) -> dict:
    fn()
    ms = []
    for _ in range(runs):
        t = time.perf_counter()
        fn()
        ms.append((time.perf_counter() - t) * 1000)
    ms.sort()
    return {"p50_ms": round(statistics.median(ms), 2),
            "p90_ms": round(ms[max(0, int(len(ms) * 0.9) - 1)], 2), "runs": runs}


def words(rnd: random.Random, n: int) -> str:
    vocab = ["order", "late", "supplier", "lavender", "shipment", "invoice", "stock", "PO",
             "received", "customer", "price", "batch", "lot", "week", "total", "units"]
    out, size = [], 0
    while size < n:
        w = rnd.choice(vocab)
        out.append(w)
        size += len(w) + 1
    return " ".join(out)[:max(1, n)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notebook", type=Path, required=True)
    ap.add_argument("--shape", type=Path, required=True)
    ap.add_argument("--runs", type=int, default=15)
    args = ap.parse_args(argv)
    from operating.record_door import context, sealed
    from operating.tmp import mkdtemp
    from operating.tests.test_record_door import Env, who
    from operator_api import work_log as wl
    from operator_api.notebook import NotebookStore
    from operator_api.tests.test_work_log import Guard
    from operating.saved_tiles import TileStore

    tmp = Path(mkdtemp())
    (tmp / "door").mkdir()
    env = Env(tmp / "door", budgets={"people": {"default": {"10m": 10 ** 9, "day": 10 ** 9,
                                                            "source": "bench"}},
                                     "global": {"day": 10 ** 10, "source": "bench"}})
    context.use_door(env.sealer, env.client)
    shape = json.loads(args.shape.read_text())
    rnd = random.Random(1214)
    out: dict = {"inputs": {}, "reads": {}}
    owner = who("oid-owner", ["Door.FullReader", "Door.Staff"])

    for mode in ("off", "on"):
        with mock.patch.dict(os.environ, {sealed.SWITCH: mode}):
            # notes: the real notebook, its texts sealed in place for "on"
            nbdir = tmp / f"nb-{mode}"
            nbdir.mkdir()
            shutil.copy(args.notebook, nbdir / "notebook.sqlite")
            nb = NotebookStore(nbdir)
            if mode == "on":
                from operator_api.notebook import _sealed_text
                rows = nb._conn.execute("SELECT id, text FROM note").fetchall()
                for nid, text in rows:
                    nb._conn.execute("UPDATE note SET text = ? WHERE id = ?",
                                     (_sealed_text(nid, "text", text), nid))
            out["inputs"]["notes"] = nb._conn.execute("SELECT count(*) FROM note").fetchone()[0]
            with context.reading_as(owner):
                out["reads"].setdefault("notes.all", {})[mode] = timed(nb.all, args.runs)

            # Ask history: the live log's shape
            guard = Guard()
            log = wl.WorkLog(tmp / f"wl-{mode}", guard=lambda: guard)
            readers = []
            with log.batch():
                for i, r in enumerate(shape["readers"]):
                    oid = f"oid-{i}"
                    reader = SimpleNamespace(key=f"employee:{oid}", display_name=oid,
                                             email="ana@plx.example",
                                             session=SimpleNamespace(canary=False,
                                                                     view_as=False))
                    readers.append(reader)
                    for j, (tl, dl) in enumerate(zip(r["title_len"], r["detail_len"])):
                        detail = {"question": words(rnd, min(tl, 300)),
                                  "direct_answer": words(rnd, max(10, dl - 200)),
                                  "answer_id": f"a{i}-{j}",
                                  "_review": {"stream_ms": 1000, "steps": [1]}}
                        log.record(reader, kind="ask", verb="asked",
                                   title=detail["question"], thread=f"ask:c{i}-{j % max(1, r['threads'])}",
                                   source="ask", source_id=f"a{i}-{j}", detail=detail)
            busiest = max(range(len(readers)), key=lambda i: shape["readers"][i]["asks"])
            me = readers[busiest]
            out["inputs"]["asks"] = sum(r["asks"] for r in shape["readers"])
            out["inputs"]["busiest_reader_asks"] = shape["readers"][busiest]["asks"]
            with context.reading_as(who(f"oid-{busiest}")):
                out["reads"].setdefault("history.chats", {})[mode] = timed(
                    lambda: log.chats(me.key), args.runs)
                out["reads"].setdefault("history.search_own", {})[mode] = timed(
                    lambda: log.asks_matching(me.key, ["lavender"]), args.runs)
                out["reads"].setdefault("history.reopen_one", {})[mode] = timed(
                    lambda: log.ask_detail(me.key, f"a{busiest}-0"), args.runs)
            with context.reading_as(owner):
                out["reads"].setdefault("history.search_everyone", {})[mode] = timed(
                    lambda: log.asks_matching(None, ["lavender"]), max(3, args.runs // 3))
                out["reads"].setdefault("history.search_everyone", {})[mode][
                    "door_requests"] = env.client.requests if mode == "on" else 0

            # kept answers: 40 pinned tile answers of one reader
            tiles = TileStore(tmp / f"tiles-{mode}")
            with tiles._db() as conn:
                for k in range(40):
                    tid = f"t{k}"
                    conn.execute("INSERT INTO answers (tile_id, reader, oid, question, status) "
                                 "VALUES (?, 'k', 'oid-owner', 'q', 'asking')", (tid,))
            for k in range(40):
                tiles.pin("k", f"t{k}", answer={"direct_answer": words(rnd, 3000)},
                          marks=None, door_mark=None, as_of=None)
            with context.reading_as(owner):
                out["reads"].setdefault("tiles.pinned", {})[mode] = timed(
                    lambda: tiles.pinned("k"), args.runs)
    for name, both in out["reads"].items():
        if "off" in both and "on" in both:
            both["added_p50_ms"] = round(both["on"]["p50_ms"] - both["off"]["p50_ms"], 2)
    out["note"] = ("in-process local door with the interim key (what runs on the box until the "
                   "Lambda exists); a Lambda adds one network round trip per door request")
    json.dump(out, sys.stdout, indent=1)
    print()
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
