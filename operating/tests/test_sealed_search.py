"""Sealed search index: same answers as the retrievers' definition, the reader's predicate
before any rank, nothing readable on disk, tampering refused, unknown input fails closed."""
from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np

from operating.crypto.errors import CryptoError
from operating.crypto.local import LocalDevProvider
from operating.sealed_search import build as b
from operating.sealed_search import index as ix
from operating.sealed_search.sealed import DATA_CLASS, SCOPE, Sealer

DEV = {"PLX_CRYPTO_LOCAL_DEV": "1"}
DIM = 64
MODEL = "test/model"
UNITS = ["mail:u-a", "mail:u-b", "teams:t-1"]
MARKS = ["finance", "pii"]
KINDS = ["mail", "teams"]
WORDS = ["alpha", "beta", "gamma", "delta", "invoic", "po100", "croda", "ship", "late", "zeta"]
PLANT_LEX, PLANT_ID = "zqxplantedlexeme", "chunk-planted-777"
HEADER_WORDS = ["Invoice", "shipment", "delivery", "quotation", "Hamilton", "warehouse",
                "statement", "order", "pallet", "reminder"]


def corpus(n: int, seed: int = 1) -> list[dict]:
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        k = int(rng.integers(1, 6))
        lx = list(dict.fromkeys(rng.choice(WORDS, size=k).tolist()))
        if i == 0:
            lx.append(PLANT_LEX)
        rows.append({
            "chunk_id": PLANT_ID if i == 0 else f"c{i:05d}",
            "key": UNITS[i % 3], "markings": [MARKS[i % 2]] if i % 5 == 0 else [],
            "kind": KINDS[i % 3 == 2], "item": f"item{i // 3}",
            "vector": (rng.standard_normal(DIM).astype(np.float16) if i % 7 else None),
            "lx": lx, "tf": [int(rng.integers(1, 4)) for _ in lx],
            "header": " ".join(rng.choice(HEADER_WORDS, size=int(rng.integers(1, 5))).tolist())
            + f" n{i}"})
    return rows


def cat(words_only: bool = False) -> dict:
    return {"units": UNITS, "kinds": KINDS, "markings": MARKS, "embed_model": MODEL, "dim": DIM,
            "words_only": words_only}


class Built:
    def __init__(self, tmp: Path, rows: list[dict], segments: int = 2, words_only: bool = False):
        self.dir = tmp / "idx"
        self.dir.mkdir()
        self.key_file = LocalDevProvider.create_key_file(tmp / "k.json", ["comms-kek"])
        keyring = b.keyring_for(self.dir, str(self.key_file))
        self.index_id = os.urandom(8).hex()
        keyring.write_key(DATA_CLASS, SCOPE, self.index_id)
        sealer = Sealer(keyring, self.index_id)
        segs, per = {}, max(1, -(-len(rows) // segments))
        for s in range(segments):
            w = b.SegmentWriter(sealer, self.dir, s, cat(words_only))
            for r in rows[s * per:(s + 1) * per]:
                w.add(r["chunk_id"], r["key"], r["markings"], r["kind"], r["item"], r["vector"],
                      r["lx"], r["tf"], r["header"])
            segs[s] = w.finish()
        c = cat(words_only)
        if words_only:   # the build's one lexicon (build.global_lexicon)
            c["lexicon"] = b.global_lexicon(sealer, self.dir, segs)
        b.seal_manifest(keyring, self.dir, self.index_id, c, segs)

    def load(self, key_file=None) -> ix.SealedIndex:
        return ix.SealedIndex.load(self.dir, b.keyring_for(self.dir, str(key_file or
                                                                         self.key_file)))


def readable(r: dict, scope: dict) -> bool:
    return (r["key"] in scope["allowed"] and set(r["markings"]) <= set(scope["held"])
            and (scope["kinds"] is None or r["kind"] in scope["kinds"]))


def shape(rows: list[tuple[str, float, str]], limit: int, deep=None) -> list[tuple[str, float]]:
    rows = sorted(rows, key=lambda r: (-r[1], r[0]))
    if deep is not None:
        rows = rows[:deep]
    kept, per = [], {}
    for cid, s, item in rows:
        if per.get(item, 0) < 2:
            per[item] = per.get(item, 0) + 1
            kept.append((cid, s))
        if len(kept) >= limit:
            break
    return kept


def ref_bm25(rows, scope, lexemes, limit):
    """Okapi BM25 as retrievers.bm25 defines it, with exact statistics over readable rows."""
    vis = [r for r in rows if readable(r, scope)]
    n = len(vis)
    if not n:
        return []
    avgdl = sum(len(r["lx"]) for r in vis) / n
    df = {l: sum(1 for r in vis if l in r["lx"]) for l in lexemes}
    present = [l for l in dict.fromkeys(lexemes) if df[l]]
    if n >= 1000:
        heavy = [l for l in present if df[l] > 0.25 * n]
        if len(heavy) < len(present):
            present = [l for l in present if l not in heavy]
    out = []
    for r in vis:
        s = 0.0
        tfs = dict(zip(r["lx"], r["tf"]))
        for l in present:   # summed in the query's lexeme order, as the index sums
            if l in tfs:
                f = tfs[l]
                idf = math.log(1 + (n - df[l] + 0.5) / (df[l] + 0.5))
                s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(r["lx"]) / avgdl))
        if s > 0:
            out.append((r["chunk_id"], s, r["item"]))
    return shape(out, limit)


def ref_dense(rows, scope, q, limit, collapse=True):
    """Without ``collapse``: the SQL shape (limit x 4 best, 2 per item). With it: every
    readable row best first, 2 per item, and near-identical meaning as one item: a row at
    cosine >= NEAR_COS to an earlier group's first row joins it (the earliest), at most
    GROUP_CAP per group; ``limit`` rows."""
    out, unit = [], {}
    for r in rows:
        if r["vector"] is not None and readable(r, scope):
            v = r["vector"].astype(np.float32)
            unit[r["chunk_id"]] = v / np.linalg.norm(v)
            out.append((r["chunk_id"], float(v @ q / (np.linalg.norm(v) * np.linalg.norm(q))),
                        r["item"]))
    if not collapse:
        return shape(out, limit, limit * 4)
    kept, groups = [], []
    for cid, s in shape(out, len(out) + 1):
        for g in groups:
            if float(unit[g[0]] @ unit[cid]) >= ix.NEAR_COS:
                if len(g) < ix.GROUP_CAP:
                    g.append(cid)
                    kept.append((cid, s))
                break
        else:
            groups.append([cid])
            kept.append((cid, s))
        if len(kept) >= limit:
            break
    return kept


SCOPES = {
    "owner": {"allowed": UNITS, "held": MARKS, "kinds": None},
    "one_mailbox": {"allowed": ["mail:u-b"], "held": [], "kinds": None},
    "teams_kind": {"allowed": UNITS, "held": ["pii"], "kinds": ["teams"]},
    "unknown_unit": {"allowed": ["mail:nobody"], "held": MARKS, "kinds": None},
}


class SealedIndexTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_same_answers_as_definition_and_predicate_first_at_n_1_10_60(self):
        rng = np.random.default_rng(5)
        for n in (1, 10, 60):
            rows = corpus(n, seed=n)
            sub = self.tmp / f"n{n}"
            sub.mkdir()
            index = Built(sub, rows).load()
            self.assertEqual(index.n_docs, n)
            for name, scope in SCOPES.items():
                allowed_ids = {r["chunk_id"] for r in rows if readable(r, scope)}
                for _ in range(3):
                    q = rng.standard_normal(DIM).astype(np.float32)
                    got = index.dense(scope, [q.tolist()], MODEL, 5, rerank=10 ** 6)
                    want = ref_dense(rows, scope, q, 5)
                    self.assertEqual([c for c, _ in got], [c for c, _ in want], (n, name))
                    plain = index.dense(scope, [q.tolist()], MODEL, 5, rerank=10 ** 6,
                                        collapse=False)
                    self.assertEqual([c for c, _ in plain],
                                     [c for c, _ in ref_dense(rows, scope, q, 5, False)])
                    for (_, a), (_, w) in zip(got, want):
                        self.assertAlmostEqual(a, w, places=4)
                    self.assertTrue({c for c, _ in got} <= allowed_ids, (n, name))
                    lex = rng.choice(WORDS + [PLANT_LEX, "absent"], size=3).tolist()
                    got_b = index.bm25(scope, lex, 7, mode="exact")
                    want_b = ref_bm25(rows, scope, lex, 7)
                    self.assertEqual([c for c, _ in got_b], [c for c, _ in want_b], (n, name, lex))
                    self.assertTrue({c for c, _ in got_b} <= allowed_ids, (n, name))
                    if name == "unknown_unit":
                        self.assertEqual(got, [])
                        self.assertEqual(got_b, [])

    def test_near_identical_runs_count_as_one_item(self):
        """A run of near-identical rows of distinct items (a weekly task, one bot reminder)
        keeps GROUP_CAP of them (and two with group_cap=2); the next distinct rows take the other places, best first,
        with their own cosines; nothing outside the reader's units; N = 1, 10 and 60 runs."""
        rng = np.random.default_rng(11)
        q = rng.standard_normal(DIM).astype(np.float32)
        q /= np.linalg.norm(q)
        for run in (1, 10, 60):
            rows = corpus(80, seed=run)
            base = (q + 0.05 * rng.standard_normal(DIM)).astype(np.float32)
            for i in range(run):     # distinct items, cosine ~0.999 to each other
                v = base + 0.001 * rng.standard_normal(DIM).astype(np.float32)
                rows.append({**rows[1], "chunk_id": f"run{i:03d}", "item": f"run-item{i}",
                             "key": "mail:u-b", "markings": [], "vector": v.astype(np.float16),
                             "lx": ["alpha"], "tf": [1], "header": "run"})
            for i in range(3):       # distinct rows, near the question, not near each other
                v = q + 0.15 * rng.standard_normal(DIM).astype(np.float32)
                rows.append({**rows[1], "chunk_id": f"other{i}", "item": f"other-item{i}",
                             "key": "mail:u-b", "markings": [], "vector": v.astype(np.float16),
                             "lx": ["alpha"], "tf": [1], "header": "other"})
            sub = self.tmp / f"run{run}"
            sub.mkdir()
            index = Built(sub, rows).load()
            for name in ("owner", "one_mailbox"):
                scope = SCOPES[name]
                got = index.dense(scope, [q.tolist()], MODEL, 10, rerank=10 ** 6)
                want = ref_dense(rows, scope, q, 10)
                self.assertEqual([c for c, _ in got], [c for c, _ in want], (run, name))
                ids = [c for c, _ in got]
                self.assertEqual(sum(c.startswith("run") for c in ids), min(run, ix.GROUP_CAP))
                self.assertTrue({"other0", "other1", "other2"} <= set(ids), (run, name, ids))
                self.assertEqual([s for _, s in got], sorted((s for _, s in got), reverse=True))
                two = [c for c, _ in index.dense(scope, [q.tolist()], MODEL, 10,
                                                 rerank=10 ** 6, group_cap=2)]
                self.assertEqual(sum(c.startswith("run") for c in two), min(run, 2))
                with self.assertRaises(ix.IndexInputError):
                    index.dense(scope, [q.tolist()], MODEL, 10, group_cap=0)
                small = index.dense(scope, [q.tolist()], MODEL, 10, rerank=1)
                self.assertEqual(small, got, (run, name))    # a run past the pool: pool grows
                plain = [c for c, _ in index.dense(scope, [q.tolist()], MODEL, 10,
                                                   rerank=10 ** 6, collapse=False)]
                self.assertEqual(sum(c.startswith("run") for c in plain), min(run, 10))
                self.assertTrue(set(ids) <= {r["chunk_id"] for r in rows if readable(r, scope)})

    def test_sign_bit_kernel_equals_the_numpy_pass(self):
        """hamming_kernel.c returns the same rows as the numpy pass (every reader, every r,
        N = 1, 10, 60); without a compiler the numpy pass runs and is logged."""
        from operating.sealed_search import kernel
        self.assertIsNotNone(kernel.hamming_lib(), "the kernel builds on a test host")
        rng = np.random.default_rng(3)
        for n in (1, 10, 60):
            sub = self.tmp / f"k{n}"
            sub.mkdir()
            index = Built(sub, corpus(n, seed=n)).load()
            for name, scope in SCOPES.items():
                readable = index.scope_mask(scope)[1]
                for r in (1, 3, 1000):
                    q = rng.standard_normal(DIM).astype(np.float32)
                    got = index.nearest_codes(q, readable, r)
                    with mock.patch.object(kernel, "hamming_lib", return_value=None):
                        want = index.nearest_codes(q, readable, r)
                    self.assertEqual(got.tolist(), want.tolist(), (n, name, r))
            rows = (rng.standard_normal((n, DIM)) * 3).astype(np.float16)
            q = rng.standard_normal(DIM).astype(np.float32)
            dot, norm = index.dot_norm(rows, q)
            with mock.patch.object(kernel, "hamming_lib", return_value=None):
                wdot, wnorm = index.dot_norm(rows, q)
            np.testing.assert_allclose(dot, wdot, rtol=1e-5, atol=1e-4)
            np.testing.assert_allclose(norm, wnorm, rtol=1e-5)
        for words in (1, 3, 16, 17):   # the vector path's 16-byte steps and the tail
            codes = rng.integers(0, 2 ** 63, size=(500, words), dtype=np.uint64)
            codes[0] = 0
            qc = rng.integers(0, 2 ** 63, size=words, dtype=np.uint64)
            ok = np.ones(500, dtype=np.bool_)
            ok[::7] = False
            dist = np.empty(500, dtype=np.uint16)
            hist = np.zeros(words * 64 + 2, dtype=np.int64)
            so = kernel.hamming_lib()
            so.hamming_hist(codes.ctypes.data, 500, words, qc.ctypes.data, ok.ctypes.data,
                            words * 64 + 1, dist.ctypes.data, hist.ctypes.data)
            want = np.bitwise_count(codes ^ qc).sum(axis=1).astype(np.uint16)
            want[~ok] = words * 64 + 1
            self.assertEqual(dist.tolist(), want.tolist(), words)
            self.assertEqual(hist.tolist(), np.bincount(want, minlength=words * 64 + 2).tolist())
        with mock.patch.object(kernel, "_HTRIED", False), \
                mock.patch.object(kernel, "_HLIB", None), \
                mock.patch.object(kernel, "_build", side_effect=OSError("no cc")), \
                self.assertLogs("plx.sealed_search", "WARNING") as logs:
            self.assertIsNone(kernel.hamming_lib())
        self.assertIn("sealed_search_hamming_fallback", logs.output[0])

    def test_fuzzy_matches_the_retriever_definition(self):
        from operating.sealed_search import trigram
        rows = corpus(300)           # more headers than one compressed block (64)
        index = Built(self.tmp, rows).load()
        for name, scope in SCOPES.items():
            for terms in (["invoise"], ["shipmnet", "warehose"], ["hamiltn"], ["zzzzzz"]):
                for pool in (3000, 4):
                    got = index.fuzzy(scope, terms, 5, pool=pool)
                    matched = []
                    for r in rows:   # table order: the order rows were built
                        if not readable(r, scope):
                            continue
                        s = sum(ws for ws in (trigram.word_similarity(t, r["header"])
                                              for t in terms) if ws >= 0.5)
                        if s > 0:
                            matched.append((r["chunk_id"], s, r["item"]))
                        if len(matched) >= pool:
                            break
                    want = shape(matched, 5, 20)
                    self.assertEqual([c for c, _ in got], [c for c, _ in want], (name, terms, pool))
        # a word some readable row holds as typed is not a typo: left to the word list
        self.assertTrue(index.holds_word(SCOPES["owner"], "alpha"))
        self.assertFalse(index.holds_word(SCOPES["unknown_unit"], "alpha"))
        self.assertEqual(index.fuzzy_terms(SCOPES["owner"], ["alpha"], 5), [])

    def test_bm25_today_rules_keep_frequent_words_coordinated(self):
        """Today's candidate rule: a lexeme in more than RARE_CAP readable rows adds only rows
        holding every such lexeme; the exact mode ranks rows holding any of them."""
        rows = []
        for i in range(40):
            lx = ["common"] if i % 2 else ["common", "other"]
            if i < 4:
                lx = ["other"]
            rows.append({"chunk_id": f"r{i:02d}", "key": UNITS[0], "markings": [], "kind": "mail",
                         "item": f"i{i}", "vector": None, "lx": lx, "tf": [1] * len(lx),
                         "header": "h"})
        index = Built(self.tmp, rows, segments=1).load()
        owner = SCOPES["owner"]
        with mock.patch.object(ix, "RARE_CAP", 3), mock.patch.object(ix, "COMMON_MIN_ROWS", 10 ** 6):
            today = {c for c, _ in index.bm25(owner, ["common", "other"], 50, mode="today")}
            exact = {c for c, _ in index.bm25(owner, ["common", "other"], 50, mode="exact")}
        # rows holding both, the first RARE_CAP (3 here) in table order, as today's LIMIT reads
        both = [r["chunk_id"] for r in rows if {"common", "other"} <= set(r["lx"])]
        anyw = {r["chunk_id"] for r in rows}
        self.assertEqual(today, set(both[:3]))
        self.assertEqual(exact, anyw)
        with self.assertRaises(ix.IndexInputError):
            index.bm25(owner, ["common"], 5, mode="guess")

    def test_nothing_readable_on_disk(self):
        rows = corpus(60)
        planted_vec = rows[1]["vector"]
        Built(self.tmp, rows)
        needles = [PLANT_LEX.encode(), PLANT_ID.encode(), b"mail:u-a", b"finance", b"Hamilton",
                   b"warehouse",
                   b"invoic", planted_vec.astype("<f2").tobytes()[:32]]
        files = [p for p in (self.tmp / "idx").iterdir()]
        self.assertTrue(any(p.suffix == ".vec" for p in files))
        for path in files:
            data = path.read_bytes()
            for needle in needles:
                self.assertNotIn(needle, data, f"{needle!r} readable in {path.name}")

    def test_tampered_moved_or_foreign_key_refused(self):
        built = Built(self.tmp, corpus(60))
        index = built.load()
        q = [1.0] * DIM
        self.assertTrue(index.dense(SCOPES["owner"], [q], MODEL, 5))
        # one flipped byte in a posting block
        path = built.dir / "s0000.pd_gaps"
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 1
        path.write_bytes(bytes(data))
        with self.assertRaises(CryptoError):
            built.load()

    def test_block_moved_between_segments_and_rows_swapped_refused(self):
        built = Built(self.tmp, corpus(60))
        (built.dir / "s0001.doc_len").write_bytes((built.dir / "s0000.doc_len").read_bytes())
        with self.assertRaises(CryptoError):
            built.load()
        (self.tmp / "b2").mkdir()
        built2 = Built(self.tmp / "b2", corpus(60))
        index = built2.load()
        seg = index.segments[0]
        vec = built2.dir / "s0000.vec"
        raw = bytearray(vec.read_bytes())
        stride = seg.vectors.stride
        head = len(raw) - stride * seg.meta["n_vec"]
        a, c = raw[head:head + stride], raw[head + stride:head + 2 * stride]
        raw[head:head + stride], raw[head + stride:head + 2 * stride] = c, a
        vec.write_bytes(bytes(raw))
        with self.assertRaises(CryptoError):
            built2.load().exact_rows(np.array([0]))

    def test_truncated_or_overwritten_vector_rows_refused(self):
        """A vector file shorter than its rows refuses to load; a row overwritten in
        place fails authentication when the re-rank opens it; a row outside the file is refused."""
        from operating.crypto.errors import FormatError
        built = Built(self.tmp, corpus(60))
        vec = sorted(built.dir.glob("*.vec"))[0]
        index = built.load()
        with self.assertRaises(FormatError):
            index.segments[0].vectors.read([10 ** 6])
        raw = bytearray(vec.read_bytes())
        raw[-5] ^= 1
        vec.write_bytes(bytes(raw))
        last = index.segments[0].meta["n_vec"] - 1
        with self.assertRaises(CryptoError):
            built.load().segments[0].vectors.read([last])
        vec.write_bytes(bytes(raw[:-100]))
        with self.assertRaises(FormatError):
            built.load()

    def test_other_key_file_refused(self):
        built = Built(self.tmp, corpus(10))
        other = LocalDevProvider.create_key_file(self.tmp / "other.json", ["comms-kek"])
        with self.assertRaises(CryptoError):
            built.load(other)

    def test_unknown_input_fails_closed(self):
        index = Built(self.tmp, corpus(20)).load()
        owner = SCOPES["owner"]
        bad = [lambda: index.dense(owner, [[0.1] * DIM], "other/model", 5),
               lambda: index.dense(owner, [[0.1] * (DIM - 1)], MODEL, 5),
               lambda: index.dense(owner, [[float("nan")] * DIM], MODEL, 5),
               lambda: index.dense(owner, [[0.0] * DIM], MODEL, 5),
               lambda: index.dense(owner, [[0.1] * DIM], MODEL, 0),
               lambda: index.dense({"allowed": "mail:u-a", "held": []}, [[0.1] * DIM], MODEL, 5),
               lambda: index.bm25(owner, "alpha", 5),
               lambda: index.bm25(owner, ["alpha", ""], 5),
               lambda: index.bm25(owner, ["alpha"], True)]
        for call in bad:
            with self.assertRaises(ix.IndexInputError):
                call()

    def test_build_refuses_rows_outside_the_catalog(self):
        key_file = LocalDevProvider.create_key_file(self.tmp / "k.json", ["comms-kek"])
        (self.tmp / "d").mkdir()
        keyring = b.keyring_for(self.tmp / "d", str(key_file))
        keyring.write_key(DATA_CLASS, SCOPE, "abc")
        w = b.SegmentWriter(Sealer(keyring, "abc"), self.tmp / "d", 0, cat())
        self.addCleanup(w.vec_writer.close)
        good = dict(chunk_id="c", key="mail:u-a", markings=[], kind="mail", item="i",
                    vector=None, lx=["a"], tf=[1])
        for change in ({"key": "mail:new"}, {"markings": ["secret"]}, {"kind": "fax"},
                       {"tf": [300]}, {"tf": [1, 2]}, {"vector": np.ones(DIM - 1)}):
            with self.assertRaises(b.BuildError):
                w.add(**{**good, **change})


class DeltaSegmentTest(unittest.TestCase):
    """``SealedIndex.extend`` (a delta segment): after rows deleted (the delete log), rewritten
    under their own id (a re-embed, a re-chunk) and new (a new unit and kind among them), every
    retriever answers as its definition over the rows as they are now, the reader's predicate
    first; the replaced rows are never returned; at 1, 10 and 60 rows changed."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def test_answers_follow_the_rows_as_they_are_now_at_1_10_60(self):
        from operating.sealed_search import trigram
        rng = np.random.default_rng(11)
        for n in (1, 10, 60):
            base = corpus(120, seed=n)
            sub = self.tmp / f"n{n}"
            sub.mkdir()
            index = Built(sub, base).load()
            fresh = corpus(n + 3, seed=1000 + n)
            gone = [r["chunk_id"] for r in base[1:1 + n]]          # deleted
            rewritten = [dict(r, chunk_id=base[60 + i]["chunk_id"])  # same id, new content
                         for i, r in enumerate(fresh[:min(n, 50)])]
            new = [dict(r, chunk_id=f"new{i:03d}") for i, r in enumerate(fresh[min(n, 50):])]
            new[0] = dict(new[0], key="mail:u-new", kind="planner")   # outside the catalog
            delta_rows = rewritten + new
            units, kinds = UNITS + ["mail:u-new"], KINDS + ["planner"]
            w = b.SegmentWriter(None, None, 9, {"units": units, "kinds": kinds,
                                                "markings": MARKS, "dim": DIM})
            for r in delta_rows:
                w.add(r["chunk_id"], r["key"], r["markings"], r["kind"], r["item"],
                      r["vector"], r["lx"], r["tf"], r["header"])
            with index.rw.write():
                got = index.extend(w.arrays(), w.vectors(), gone=gone, units=units,
                                   kinds=kinds, cutoff={"column": "written_xid",
                                                        "snapshot": "9:9:", "value": "8"})
            replaced = set(gone) | {r["chunk_id"] for r in rewritten}
            now = [r for r in base if r["chunk_id"] not in replaced] + delta_rows
            self.assertEqual(got["dropped"], len(replaced))
            self.assertEqual(got["added"], len(delta_rows))
            self.assertEqual(int(index.alive.sum()), len(now))
            scopes = {**SCOPES, "new_unit": {"allowed": ["mail:u-new"], "held": MARKS,
                                             "kinds": None},
                      "planner": {"allowed": units, "held": MARKS, "kinds": ["planner"]}}
            for name, scope in scopes.items():
                ok = {r["chunk_id"] for r in now if readable(r, scope)}
                for _ in range(3):
                    q = rng.standard_normal(DIM).astype(np.float32)
                    d = index.dense(scope, [q.tolist()], MODEL, 5, rerank=10 ** 6)
                    self.assertEqual([c for c, _ in d],
                                     [c for c, _ in ref_dense(now, scope, q, 5)], (n, name))
                    lex = rng.choice(WORDS + [PLANT_LEX], size=3).tolist()
                    bm = index.bm25(scope, lex, 7, mode="exact")
                    self.assertEqual([c for c, _ in bm],
                                     [c for c, _ in ref_bm25(now, scope, lex, 7)], (n, name))
                    self.assertTrue({c for c, _ in d + bm} <= ok)
                terms = ["shipmnet", "invoise"]
                fz = index.fuzzy(scope, terms, 5)
                matched = []
                for r in now:   # table order: the build's rows, then the delta's
                    if readable(r, scope):
                        s_ = sum(ws for ws in (trigram.word_similarity(t, r["header"])
                                               for t in terms) if ws >= 0.5)
                        if s_ > 0:
                            matched.append((r["chunk_id"], s_, r["item"]))
                self.assertEqual([c for c, _ in fz], [c for c, _ in shape(matched, 5, 20)],
                                 (n, name))
            # a second delta deletes one of the first delta's rows: the id map covers it
            with index.rw.write():
                index.extend(b.SegmentWriter(None, None, 10, {"units": units, "kinds": kinds,
                                                              "markings": MARKS, "dim": DIM}
                                             ).arrays(), np.zeros((0, DIM * 2), np.uint8),
                             gone=[new[0]["chunk_id"]], units=units, kinds=kinds,
                             cutoff={"column": "written_xid", "snapshot": "10:10:",
                                     "value": "9"})
            self.assertEqual(index.dense(scopes["new_unit"], [rng.standard_normal(DIM).tolist()],
                                         MODEL, 5, rerank=10 ** 6), [])
            # a delta whose units do not extend this index's: refused, never mis-numbered
            with self.assertRaises(ix.IndexInputError), index.rw.write():
                index.extend(w.arrays(), w.vectors(), gone=[], units=list(reversed(units)),
                             kinds=kinds, cutoff={})


    def test_words_only_process_answers_the_word_list_alike_and_follows_deltas(self):
        """bm25-exact-1210: loaded ``words_only`` (no headers, sign bits, vectors) the word
        list is the full index's, before and after a delta (deleted, rewritten and new rows,
        a new unit), at 1, 10 and 60 changed rows; the meaning list is refused by name."""
        rng = np.random.default_rng(12)
        for n in (1, 10, 60):
            base = corpus(120, seed=n)
            sub = self.tmp / f"w{n}"
            sub.mkdir()
            built = Built(sub, base)
            full, words = built.load(), ix.SealedIndex.load(
                built.dir, b.keyring_for(built.dir, str(built.key_file)), words_only=True)
            self.assertTrue(words.words_only)
            self.assertLess(words.memory()["total"], full.memory()["total"])
            with self.assertRaises(ix.IndexInputError):
                words.dense(SCOPES["owner"], [[0.1] * DIM], MODEL, 5)
            fresh = corpus(n + 3, seed=2000 + n)
            gone = [r["chunk_id"] for r in base[1:1 + n]]
            rewritten = [dict(r, chunk_id=base[60 + i]["chunk_id"])
                         for i, r in enumerate(fresh[:min(n, 50)])]
            new = [dict(r, chunk_id=f"wnew{i:03d}") for i, r in enumerate(fresh[min(n, 50):])]
            new[0] = dict(new[0], key="mail:u-new")
            units = UNITS + ["mail:u-new"]
            w = b.SegmentWriter(None, None, 9, {"units": units, "kinds": KINDS,
                                                "markings": MARKS, "dim": DIM})
            for r in rewritten + new:
                w.add(r["chunk_id"], r["key"], r["markings"], r["kind"], r["item"],
                      r["vector"], r["lx"], r["tf"], r["header"])
            replaced = set(gone) | {r["chunk_id"] for r in rewritten}
            now = [r for r in base if r["chunk_id"] not in replaced] + rewritten + new
            for index in (full, words):
                with index.rw.write():
                    index.extend(w.arrays(), w.vectors(), gone=gone, units=units, kinds=KINDS,
                                 cutoff={"column": "written_xid", "snapshot": "9:9:",
                                         "value": "8"})
            scopes = {**SCOPES, "new_unit": {"allowed": ["mail:u-new"], "held": MARKS,
                                             "kinds": None}}
            for name, scope in scopes.items():
                for _ in range(3):
                    lex = rng.choice(WORDS + [PLANT_LEX], size=3).tolist()
                    got = words.bm25(scope, lex, 7)
                    self.assertEqual(got, full.bm25(scope, lex, 7), (n, name))
                    self.assertEqual([c for c, _ in got],
                                     [c for c, _ in ref_bm25(now, scope, lex, 7)], (n, name))


    def test_one_lexicon_refuses_two_lexemes_with_one_hash(self):
        """The one lexicon lets a segment name a lexeme by hash alone; two different texts with
        one hash would make that wrong, so the build stops (fail closed)."""
        key = LocalDevProvider.create_key_file(self.tmp / "kc.json", ["comms-kek"])
        d = self.tmp / "coll"
        d.mkdir()
        keyring = b.keyring_for(d, str(key))
        iid = os.urandom(8).hex()
        keyring.write_key(DATA_CLASS, SCOPE, iid)
        sealer = Sealer(keyring, iid)

        def seg(i, words, hashes):
            blob = "".join(words).encode()
            offs = np.cumsum([0] + [len(w.encode()) for w in words]).astype(np.uint32)
            return {"arrays": {
                "lex_hash": sealer.write_array(d / f"h{i}", f"h{i}", np.array(hashes, np.int64)),
                "lex_blob": sealer.write_array(d / f"b{i}", f"b{i}", np.frombuffer(blob, np.uint8)),
                "lex_offs": sealer.write_array(d / f"o{i}", f"o{i}", offs)}}
        same = {0: seg(0, ["alpha", "beta"], [1, 2]), 1: seg(1, ["alpha", "gamma"], [1, 3])}
        meta = b.global_lexicon(sealer, d, same)          # one text per hash: fine
        self.assertEqual(sealer.read_array(d, meta["g_hash"], 1).tolist(), [1, 2, 3])
        for clash in ({0: seg(2, ["alpha"], [7]), 1: seg(3, ["alphb"], [7])},
                      {0: seg(4, ["alpha"], [7]), 1: seg(5, ["alph"], [7])}):
            with self.assertRaises(b.BuildError):
                b.global_lexicon(sealer, d, clash)

    def test_compact_postings_answer_exactly_at_1_10_60(self):
        """The compact form (variable-byte gaps, nibble frequencies; a words-only build's):
        the exact list equals the definition and the plain form's, with frequencies past the
        nibble (tf 16..256), at 1, 10 and 60 rows (its size is measured on the real table)."""
        rng = np.random.default_rng(21)
        for n in (1, 10, 60):
            rows = corpus(n, seed=300 + n)
            for i, r in enumerate(rows):   # frequencies past the nibble on some rows
                if i % 3 == 0 and r["tf"]:
                    r["tf"] = [min(256, t * 40) for t in r["tf"]]
            sub = self.tmp / f"c{n}"
            sub.mkdir()
            (sub / "p").mkdir()
            (sub / "c").mkdir()
            plain, compact = Built(sub / "p", rows), Built(sub / "c", rows, words_only=True)
            a = plain.load()
            c = ix.SealedIndex.load(compact.dir, b.keyring_for(compact.dir,
                                                                str(compact.key_file)),
                                    words_only=True)
            self.assertIsInstance(c.segments[0].pd, __import__(
                "operating.sealed_search.packed", fromlist=["VarPacked"]).VarPacked)
            self.assertIsNotNone(c.segments[0].lexicon)      # one lexicon, no segment texts
            self.assertEqual(c.segments[0].lex_blob, b"")
            for name, scope in SCOPES.items():
                for _ in range(4):
                    lex = rng.choice(WORDS + [PLANT_LEX, "absent"], size=3).tolist()
                    got = c.bm25(scope, lex, 7)
                    self.assertEqual(got, a.bm25(scope, lex, 7), (n, name, lex))
                    self.assertEqual([x for x, _ in got],
                                     [x for x, _ in ref_bm25(rows, scope, lex, 7)], (n, name))


class FollowerTest(unittest.TestCase):
    """``delta.Follower`` on a real Postgres with the train's stamps (``dp_train
    stamp-search``): after inserts (a new unit and kind among them), a rewritten chunk (its
    text and vector), a delete and a transaction open during the catch-up that commits after
    it, the followed index answers dense, BM25 and fuzzy exactly as a fresh build of the table
    as it is now; a request after a commit is answered after a catch-up that saw it; a failed
    catch-up is said (``behind``), never silent. At 1, 10 and 60 new chunks."""

    def setUp(self):
        try:
            import psycopg  # noqa: F401
            from operating.tests.search_fixture import FixtureDb
        except Exception as exc:  # noqa: BLE001 - said
            self.skipTest(f"no psycopg or search fixture: {exc}")
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.FixtureDb = FixtureDb

    def test_narrow_build_and_follow_use_only_the_active_vectors(self):
        import psycopg
        from operating.pg import dp_train
        from operating.sealed_search import delta
        from operating.tests import search_fixture as sf

        for narrow in (True, False):
            sql = b.rows_sql(words_only=True, narrow=narrow)
            self.assertNotIn("embedding", sql)
            self.assertNotIn("chunk_vectors", sql)
            self.assertNotIn("c.header", sql)
        self.assertNotIn("c.embedding", b.rows_sql(words_only=False, narrow=True))
        key = LocalDevProvider.create_key_file(self.tmp / "key.json", ["comms-kek"])
        scope = {"allowed": [sf.PURCHASING], "held": [], "kinds": None}
        q = sf.HashEmbedder().embed(["castile soap"])
        with self.FixtureDb() as db, psycopg.connect(db.dsn, autocommit=True) as c:
            dp_train.stamp_search(c)
            c.execute("UPDATE search.vector_mode SET mode = 'narrow'")
            base = dict(sf.chunks()[0], dup_group=None)

            def add(row):
                db.add([row])
                c.execute("INSERT INTO search.chunk_vectors (kind, content_sha, embed_model, embedding) "
                          "SELECT kind, content_sha, embed_model, embedding FROM search.chunks "
                          "WHERE chunk_id = %s", (row["chunk_id"],))
                c.execute("UPDATE search.chunks SET embedding = NULL, embed_model = NULL "
                          "WHERE chunk_id = %s", (row["chunk_id"],))

            add(base)
            # A different model on the same hash must never fan out the chunk.
            c.execute("INSERT INTO search.chunk_vectors (kind, content_sha, embed_model, embedding) "
                      "SELECT kind, content_sha, 'other', embedding FROM search.chunk_vectors")
            indexes = []
            for words in (False, True):
                path = self.tmp / ("words" if words else "dense")
                b.build(db.dsn, path, dev_key_file=str(key), workers=1, segment_blocks=1000,
                        sub_blocks=100, words_only=words, log=lambda *_a, **_k: None)
                index = ix.SealedIndex.load(path, b.keyring_for(path, str(key)), words_only=words)
                self.assertEqual(index.n_docs, 1)
                indexes.append(index)
            full, words = indexes
            self.assertEqual([k for k, _ in full.dense(scope, q, sf.MODEL, 5)], [base["chunk_id"]])
            # Distinct source items so the retriever's per-item grouping does not
            # obscure whether the pending chunk is still in the lexical index.
            add(dict(base, chunk_id="additional#0", source_handle="graph-mail://purchasing/extra",
                     body="castile soap shipment"))
            db.add([dict(base, chunk_id="pending#0", source_handle="graph-mail://purchasing/pending",
                         body="castile soap awaiting a vector")])
            for index in indexes:
                delta.chunk_delta(c, index, c.execute("SELECT pg_current_snapshot()::text").fetchone()[0])
                self.assertEqual(index.n_docs, 3)
                self.assertEqual({k for k, _ in index.bm25(scope, ["soap"], 5)},
                                 {base["chunk_id"], "additional#0", "pending#0"})
            self.assertEqual({k for k, _ in full.dense(scope, q, sf.MODEL, 5, collapse=False)},
                             {base["chunk_id"], "additional#0"})
            self.assertEqual(len(words.vec_doc), 0)

    def test_followed_index_equals_a_fresh_build_at_1_10_60(self):
        import psycopg
        from operating.pg import dp_train
        from operating.sealed_search import delta, server
        from operating.tests import search_fixture as sf
        key = LocalDevProvider.create_key_file(self.tmp / "k.json", ["comms-kek"])
        emb = sf.HashEmbedder()
        for n in (1, 10, 60):
            with self.subTest(n=n), self.FixtureDb() as db:
                base_rows = sf.chunks()
                db.add(base_rows)
                with psycopg.connect(db.dsn, autocommit=True) as c:
                    self.assertTrue(dp_train.stamp_search(c)["stamped"])
                quiet = lambda *_a, **_k: None   # noqa: E731
                b.build(db.dsn, self.tmp / f"base{n}", dev_key_file=str(key), workers=1,
                        segment_blocks=1000, sub_blocks=100, log=quiet)
                index = ix.SealedIndex.load(self.tmp / f"base{n}",
                                            b.keyring_for(self.tmp / f"base{n}", str(key)))
                follower = delta.Follower(index, lambda: psycopg.connect(db.dsn))
                index.follower = follower
                # the word list's own build and process (bm25-exact-1210), followed alike
                b.build(db.dsn, self.tmp / f"words{n}", dev_key_file=str(key), workers=1,
                        segment_blocks=1000, sub_blocks=100, words_only=True, log=quiet)
                wkeys = b.keyring_for(self.tmp / f"words{n}", str(key))
                with self.assertRaises(ix.IndexInputError):    # no vectors: never a full load
                    ix.SealedIndex.load(self.tmp / f"words{n}", wkeys)
                words = ix.SealedIndex.load(self.tmp / f"words{n}", wkeys, words_only=True)
                words.follower = delta.Follower(words, lambda: psycopg.connect(db.dsn))
                # the writes: n new chunks (the first in a new unit and kind), one rewritten
                # (text and vector), one deleted, one in a transaction open across a catch-up
                new = [dict(base_rows[i % len(base_rows)], chunk_id=f"new{i}#0",
                            body=f"delta chunk {i} castile soap pallets reorder {i % 7}",
                            dup_group=None) for i in range(n)]
                new[0] = dict(new[0], audience_key="mail:aaaaaaaa-0000-4000-8000-00000000new1",
                              kind="planner", markings=[])
                db.add(new)
                with psycopg.connect(db.dsn, autocommit=True) as c:
                    vec = "[" + ",".join(f"{v:.6f}" for v in emb.embed(["rewritten"])[0]) + "]"
                    c.execute("UPDATE search.chunks SET body = 'rewritten liquid soap label "
                              "artwork', embedding = %s::halfvec WHERE chunk_id = 'sop1#0'",
                              (vec,))
                    c.execute("DELETE FROM search.chunks WHERE chunk_id = 'po9001#0'")
                late = psycopg.connect(db.dsn)
                late.execute("INSERT INTO search.chunks (chunk_id, source_handle, kind, header, "
                             "body, content_sha, audience_key, authority, updated_at) VALUES "
                             "('late#0', 'x://late', 'mail', 'late header shipment', "
                             "'late castile soap', %s, %s, 2, now())", ('a' * 64, sf.PURCHASING))
                follower.ensure()                   # sees the n new, the rewrite, the delete
                words.follower.ensure()
                late.commit()
                late.close()
                # a request after that commit: answered after a catch-up that saw it
                scope = {"allowed": sorted({r["audience_key"] for r in base_rows + new}
                                           | {sf.PURCHASING}),
                         "held": ["purchasing_prices"], "kinds": None}
                got = server.answer(index, {"op": "bm25", "scope": scope,
                                            "lexemes": ["late"], "limit": 5}, {})
                self.assertIn("late#0", [r[0] for r in got["rows"]])
                self.assertNotIn("behind", got)
                self.assertEqual(follower.status["catch_ups"], 2)
                got_w = server.answer(words, {"op": "bm25", "scope": scope,
                                              "lexemes": ["late"], "limit": 5}, {})
                self.assertIn("late#0", [r[0] for r in got_w["rows"]])
                b.build(db.dsn, self.tmp / f"fresh{n}", dev_key_file=str(key), workers=1,
                        segment_blocks=1000, sub_blocks=100, log=quiet)
                fresh = ix.SealedIndex.load(self.tmp / f"fresh{n}",
                                            b.keyring_for(self.tmp / f"fresh{n}", str(key)))
                self.assertEqual(int(index.alive.sum()), fresh.n_docs)
                one = {"allowed": [sf.PURCHASING], "held": [], "kinds": None}
                for sc in (scope, one, {**scope, "kinds": ["planner"]}):
                    for text in ("castile soap pallets", "label artwork approval", "rewritten"):
                        q = emb.embed([text])[0]
                        self.assertEqual(index.dense(sc, [q], sf.MODEL, 8, rerank=10 ** 6),
                                         fresh.dense(sc, [q], sf.MODEL, 8, rerank=10 ** 6),
                                         (n, text))
                    for lex in (["castil", "soap"], ["pallet", "reorder"], ["artwork"],
                                ["9001"]):
                        self.assertEqual(index.bm25(sc, lex, 10, mode="exact"),
                                         fresh.bm25(sc, lex, 10, mode="exact"), (n, lex))
                        self.assertEqual(words.bm25(sc, lex, 10), fresh.bm25(sc, lex, 10),
                                         (n, lex))
                    fz = sorted(c for c, _ in index.fuzzy(sc, ["shipmnet", "pallts"], 50))
                    self.assertEqual(fz, sorted(c for c, _ in fresh.fuzzy(
                        sc, ["shipmnet", "pallts"], 50)))
                # the database gone: the answer says the process is behind, never silent
                follower._connect = lambda: (_ for _ in ()).throw(OSError("db down"))
                follower._conn.close()
                got = server.answer(index, {"op": "bm25", "scope": scope,
                                            "lexemes": ["late"], "limit": 5}, {})
                self.assertIn("db down", got["behind"]["reason"])
                self.assertIsNotNone(follower.status["failing_since"])


class SwitchTest(unittest.TestCase):
    def test_off_by_default_and_on_without_index_is_a_typed_failure(self):
        from operating import sealed_search
        from operating.search import retrievers as rt
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(sealed_search.SWITCH, None)
            self.assertFalse(sealed_search.enabled())
        sealed_search.reset()
        with mock.patch.dict(os.environ, {sealed_search.SWITCH: "1", sealed_search.DIR: ""}):
            with self.assertRaises(sealed_search.SealedSearchUnavailable):
                rt.dense(None, SCOPES["owner"], [[0.1] * DIM], MODEL, 5)

            class Conn:
                def execute(self, *a, **k):
                    class R:
                        def fetchall(self):
                            return [("alpha",)]
                    return R()
            with self.assertRaises(sealed_search.SealedSearchUnavailable):
                rt.bm25(Conn(), SCOPES["owner"], ["alpha"], 5)
        sealed_search.reset()


class PendingGateTest(unittest.TestCase):
    def test_on_is_refused_while_pending_unless_a_rehearsal(self):
        from operating import sealed_search
        self.assertTrue(sealed_search.PENDING)
        sealed_search.reset()
        with mock.patch.dict(os.environ, {sealed_search.SWITCH: "1", sealed_search.REHEARSAL: ""}):
            with self.assertRaisesRegex(sealed_search.SealedSearchUnavailable, "refused: pending"):
                sealed_search.service()
        sealed_search.reset()


if __name__ == "__main__":
    unittest.main()


class ContentHashTest(unittest.TestCase):
    """The stored text hash: plain today, keyed with the switch on, refused without a key."""

    def setUp(self):
        from operating.sealed_search import content_hash
        self.ch = content_hash
        self.addCleanup(content_hash.clear)
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _keyring(self, tmp: Path):
        from operating.crypto import DataClass, KeyRing, MemoryKeyStore
        key_file = LocalDevProvider.create_key_file(tmp / "k.json", ["search-kek"])
        return KeyRing(MemoryKeyStore(), LocalDevProvider(key_file), {DataClass.SEARCH: "search-kek"})

    def test_off_plain_on_keyed_and_refused_without_key(self):
        import hashlib
        from operating import sealed_search
        from operating.chunking import body_sha, content_sha
        plain = hashlib.sha256(b"Subject\n\nhello").hexdigest()
        with mock.patch.dict(os.environ, {sealed_search.SWITCH: ""}):
            self.assertEqual(content_sha("Subject", "hello"), plain)
        with mock.patch.dict(os.environ, {sealed_search.SWITCH: "1"}):
            with self.assertRaises(self.ch.KeyedHashUnavailable):
                content_sha("Subject", "hello")
            with self.assertRaises(self.ch.KeyedHashUnavailable):
                body_sha("hello")
            with tempfile.TemporaryDirectory() as tmp:
                self.ch.configure(self._keyring(Path(tmp)))
                keyed = content_sha("Subject", "hello")
                self.assertRegex(keyed, r"^[0-9a-f]{64}$")   # the column's CHECK still holds
                self.assertNotEqual(keyed, plain)
                self.assertEqual(keyed, content_sha("Subject", "hello"))
                self.assertNotEqual(keyed, content_sha("Subject", "hello!"))
            with tempfile.TemporaryDirectory() as tmp2:
                self.ch.configure(self._keyring(Path(tmp2)))
                self.assertNotEqual(content_sha("Subject", "hello"), keyed)


class SearchProcessTest(unittest.TestCase):
    """The process: hardened before it loads, listens only once whole, answers as the index
    does, refuses other users, restarts without a gap through the standby socket, and a search
    that falls back to the database says so."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, DEV)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.rows = corpus(60)
        self.built = Built(self.tmp, self.rows)
        self.procs = []
        self.addCleanup(self._stop_all)

    def _stop_all(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()

    def _start(self, name: str, *extra: str, preexec=None):
        import subprocess
        import sys as _sys
        sock = self.tmp / f"{name}.sock"
        p = subprocess.Popen(
            [_sys.executable, "-m", "operating.sealed_search.server", "--dir",
             str(self.built.dir), "--socket", str(sock), "--dev-key-file",
             str(self.built.key_file), "--static", *extra],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=preexec,
            cwd=str(Path(__file__).resolve().parents[2]))
        self.procs.append(p)
        return p, sock

    def _ready(self, p):
        import json as _json
        line = p.stdout.readline()
        self.assertTrue(line, p.stderr.read() if p.poll() is not None else "no ready line")
        return _json.loads(line)

    def test_locked_answers_like_the_index_and_refuses_other_users(self):
        from operating.sealed_search.client import SocketClient
        p, sock = self._start("a")
        status = self._ready(p)
        self.assertTrue(status["memory_locked"])
        client = SocketClient([str(sock)])
        index = self.built.load()
        for name, scope in SCOPES.items():
            q = [float(x) for x in np.linspace(-1, 1, DIM)]
            self.assertEqual(client.dense(scope, [q], MODEL, 5),
                             [(c, s) for c, s in index.dense(scope, [q], MODEL, 5)], name)
            self.assertEqual(client.bm25(scope, ["alpha", "beta"], 7),
                             index.bm25(scope, ["alpha", "beta"], 7), name)
        with self.assertRaises(ix.IndexInputError):
            client.dense(SCOPES["owner"], [[0.1] * (DIM - 1)], MODEL, 5)
        p2, sock2 = self._start("other", "--allowed-uid", str(os.getuid() + 1))
        self._ready(p2)
        from operating import sealed_search
        with self.assertRaises(sealed_search.SealedSearchUnavailable):
            SocketClient([str(sock2)]).status()

    def test_refuses_to_start_without_following_its_database(self):
        import subprocess
        import sys as _sys
        done = subprocess.run(
            [_sys.executable, "-m", "operating.sealed_search.server", "--dir",
             str(self.built.dir), "--socket", str(self.tmp / "nofollow.sock"),
             "--dev-key-file", str(self.built.key_file)], capture_output=True, text=True,
            cwd=str(Path(__file__).resolve().parents[2]), timeout=120)
        self.assertEqual(done.returncode, 3)
        self.assertIn("--follow-dsn", done.stderr)
        self.assertFalse((self.tmp / "nofollow.sock").exists())

    def test_refuses_to_load_when_the_host_cannot_spare_the_memory(self):
        """Incident 2026-12-11: a restart loaded 7-8 GB into a box already out of memory. Under
        --min-available-gb the process exits 4 before opening anything; no socket is bound."""
        p, sock = self._start("short", "--min-available-gb", "100000")
        self.assertEqual(p.wait(timeout=60), 4)
        self.assertIn("MemAvailable", p.stderr.read())
        self.assertFalse(sock.exists())
        from operating.sealed_search import server
        none = str(self.tmp / "no-arcstats")
        self.assertIsNone(server.available_gb(str(self.tmp / "no-meminfo"), none))
        (self.tmp / "meminfo").write_text("MemTotal: 64771524 kB\nMemAvailable: 1048576 kB\n")
        self.assertEqual(server.available_gb(str(self.tmp / "meminfo"), none), 1.0)
        # the one definition (operating.host_memory): the ZFS ARC above its floor counts
        (self.tmp / "arcstats").write_text(
            f"13 1 0x01 1 1 1 1\nname type data\nsize 4 {5 << 30}\nc_min 4 {1 << 30}\n")
        self.assertEqual(server.available_gb(str(self.tmp / "meminfo"),
                                             str(self.tmp / "arcstats")), 5.0)

    def test_a_start_waits_for_the_memory_then_loads_and_refuses_only_after_the_wait(self):
        """12-19 8:51 PM ET: a third start in 3 h hit the start limit and stayed down 40 min. A
        start now waits (--wait-available) while MemAvailable is under the floor, loads nothing
        meanwhile, and serves once the memory is there; after the wait it still refuses (4)."""
        import time as _time
        info = self.tmp / "meminfo-wait"
        info.write_text("MemTotal: 64771524 kB\nMemAvailable: 1048576 kB\n")      # 1 GB
        none = str(self.tmp / "no-arcstats")
        p, sock = self._start("wait-load", "--min-available-gb", "2", "--wait-available", "60",
                              "--wait-poll", "0.2", "--meminfo", str(info), "--arcstats", none)
        _time.sleep(1.5)
        self.assertIsNone(p.poll())               # still waiting, not failed
        self.assertFalse(sock.exists())           # nothing loaded or bound while it waits
        info.write_text("MemTotal: 64771524 kB\nMemAvailable: 4194304 kB\n")      # 4 GB
        deadline = _time.monotonic() + 60
        while not sock.exists() and p.poll() is None and _time.monotonic() < deadline:
            _time.sleep(0.2)
        self.assertTrue(sock.exists())
        p.terminate()
        p.wait(timeout=30)
        info.write_text("MemTotal: 64771524 kB\nMemAvailable: 1048576 kB\n")
        p, sock = self._start("wait-refuse", "--min-available-gb", "2", "--wait-available", "0.5",
                              "--wait-poll", "0.1", "--meminfo", str(info), "--arcstats", none)
        self.assertEqual(p.wait(timeout=60), 4)
        self.assertIn("waiting", p.stderr.read())
        self.assertFalse(sock.exists())
        # 1 GB MemAvailable but 3 GB of ARC above its floor: over the 2 GB floor, it loads
        arc = self.tmp / "arcstats-wait"
        arc.write_text(f"13 1 0x01 1 1 1 1\nname type data\nsize 4 {4 << 30}\nc_min 4 {1 << 30}\n")
        p, sock = self._start("wait-arc", "--min-available-gb", "2", "--wait-available", "0.5",
                              "--wait-poll", "0.1", "--meminfo", str(info), "--arcstats", str(arc))
        deadline = _time.monotonic() + 60
        while not sock.exists() and p.poll() is None and _time.monotonic() < deadline:
            _time.sleep(0.2)
        self.assertTrue(sock.exists())
        p.terminate()
        p.wait(timeout=30)
        self.assertNotIn("waiting", p.stderr.read())   # it never waited: the ARC counted

    def test_lock_is_deferred_only_when_the_cgroup_cannot_swap(self):
        from operating.sealed_search import server
        cg = self.tmp / "cgroup"
        cg.write_text("0::/plx-search.slice/x.service\n")
        self.assertFalse(server.swap_forbidden(str(cg)))   # no such cgroup here: lock first
        self.assertFalse(server.swap_forbidden(str(self.tmp / "none")))

    def test_refuses_to_start_when_memory_cannot_be_locked(self):
        import resource

        def no_lock():
            resource.setrlimit(resource.RLIMIT_MEMLOCK, (0, 0))
        p, sock = self._start("nolock", preexec=no_lock)
        self.assertEqual(p.wait(timeout=60), 3)
        self.assertIn("mlockall failed", p.stderr.read())
        self.assertFalse(sock.exists())

    def test_restart_through_standby_and_reported_fallback(self):
        from operating import sealed_search
        from operating.sealed_search.client import SocketClient
        from operating.search import retrievers as rt
        a, sock_a = self._start("a")
        self._ready(a)
        b, sock_b = self._start("b")
        self._ready(b)
        thief, _ = self._start("b")          # a second process may not take a live socket
        self.assertEqual(thief.wait(timeout=60), 3)
        client = SocketClient([str(sock_a), str(sock_b)])
        q = [[0.3] * DIM]
        before = client.dense(SCOPES["owner"], q, MODEL, 5)
        a.kill()
        a.wait()
        self.assertEqual(client.dense(SCOPES["owner"], q, MODEL, 5), before)   # no gap
        b.kill()
        b.wait()
        with self.assertRaises(sealed_search.SealedSearchUnavailable):
            client.dense(SCOPES["owner"], q, MODEL, 5)

        class Reached(Exception):
            pass

        class Conn:   # the SQL retriever's first statement: proves the fallback ran it
            def execute(self, *a, **k):
                raise Reached()
        env = {sealed_search.SWITCH: "1", sealed_search.SOCKETS: f"{sock_a},{sock_b}"}
        with mock.patch.dict(os.environ, env):
            sealed_search.reset()
            with self.assertRaises(sealed_search.SealedSearchUnavailable):
                rt.dense(Conn(), SCOPES["owner"], q, MODEL, 5)
            count = sealed_search.fallback_count()
            with mock.patch.dict(os.environ, {sealed_search.FALLBACK: "sql"}):
                with self.assertRaises(Reached):
                    rt.dense(Conn(), SCOPES["owner"], q, MODEL, 5)
            self.assertEqual(sealed_search.fallback_count(), count + 1)
        sealed_search.reset()


    def test_word_list_from_the_process_exact_scoped_and_fails_safe_to_the_database(self):
        """bm25-exact-1210: with PLX_SEARCH_WORDS_PROCESS=1 the BM25 list is the process's
        exact list (every readable row, exact statistics, the reader's scope applied in the
        process); a process that does not answer falls back to the database's list, counted
        and logged; the old-mail store (box_index=False) never asks the process."""
        from operating import sealed_search
        from operating.search import retrievers as rt
        a, sock = self._start("a")
        self._ready(a)

        class Reached(Exception):
            pass

        class Conn:   # the database's list: its first statement proves it ran
            info = None

            def execute(self, *a, **k):
                raise Reached()
        env = {sealed_search.WORDS: "1", sealed_search.SOCKETS: str(sock)}
        lexemes = ["alpha", "beta", PLANT_LEX]
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(rt, "_lexemes", return_value=lexemes):
            for name, scope in SCOPES.items():
                got = rt.bm25(Conn(), scope, ["alpha beta"], 7)
                want = ref_bm25(self.rows, scope, lexemes, 7)
                self.assertEqual([c for c, _ in got], [c for c, _ in want], name)
                for (_, g), (_, w) in zip(got, want):
                    self.assertAlmostEqual(g, w, places=9)
                visible = {r["chunk_id"] for r in self.rows if readable(r, scope)}
                self.assertTrue({c for c, _ in got} <= visible, name)
            with self.assertRaises(Reached):      # another store: its own list, always
                rt.bm25(Conn(), SCOPES["owner"], ["alpha beta"], 7, box_index=False)
            a.kill()
            a.wait()
            count = sealed_search.fallback_count()
            with self.assertLogs("plx.sealed_search", "WARNING") as said, \
                    self.assertRaises(Reached):
                rt.bm25(Conn(), SCOPES["owner"], ["alpha beta"], 7)
            self.assertEqual(sealed_search.fallback_count(), count + 1)
            self.assertIn("sealed_search_fallback:sql retriever=bm25", said.output[0])
        with mock.patch.dict(os.environ, {sealed_search.WORDS: "1", sealed_search.SOCKETS: ""}), \
                mock.patch.object(rt, "_lexemes", return_value=lexemes), \
                self.assertRaises(Reached):       # switched on with no socket named: same
            rt.bm25(Conn(), SCOPES["owner"], ["alpha beta"], 7)


class TrigramKernelTest(unittest.TestCase):
    """The compiled kernel and its Python fallback give pg_trgm's values (the Python port is
    checked against Postgres on real rows by trigram_probe)."""

    def test_kernel_and_fallback_equal_the_port(self):
        from operating.sealed_search import kernel, trigram
        rng = np.random.default_rng(3)
        alphabet = list("abcdeéos ")
        texts = ["".join(rng.choice(alphabet, size=int(rng.integers(0, 40)))) for _ in range(300)]
        words_ = ["".join(rng.choice(alphabet[:-1], size=int(rng.integers(1, 9)))) for _ in range(40)]
        ids: dict = {}
        codes = [kernel.encode(t, ids, add=True) for t in texts]
        offs = np.zeros(len(codes) + 1, dtype=np.int64)
        np.cumsum([len(c) for c in codes], out=offs[1:])
        seq = np.array([c for row in codes for c in row], dtype=np.int32)
        for w in words_:
            tg = trigram.trigram_set(w)
            found = np.zeros(max(len(ids), 1), dtype=np.uint8)
            found[[ids[g] for g in tg if g in ids]] = 1
            for strict in (False, True):
                want = [trigram.word_similarity(w, t, strict=strict) for t in texts]
                got = kernel.word_similarity_many(seq, offs, np.arange(len(texts)), found,
                                                  len(tg), strict)
                self.assertIsNotNone(kernel.lib())
                np.testing.assert_allclose(got, want, rtol=0, atol=1e-7)
                with mock.patch.object(kernel, "lib", lambda: None):
                    py = kernel.word_similarity_many(seq, offs, np.arange(len(texts)), found,
                                                     len(tg), strict)
                np.testing.assert_allclose(py, want, rtol=0, atol=1e-7)

    def test_entity_arrays_sealed_and_opened_answer_the_same(self):
        from operating.sealed_search import aux
        from operating.sealed_search.entities import EntityIndex
        rows = [(f"e{i}", "party", ["acme soap", "smith jones", None][i % 3],
                 [f"ALIAS{i % 4}", "x\x1fy"], "mail:a", []) for i in range(30)]
        index = EntityIndex(rows, ["pii"])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, DEV):
            key_file = LocalDevProvider.create_key_file(Path(tmp) / "k.json", ["comms-kek"])
            keyring = b.keyring_for(Path(tmp), str(key_file))
            keyring.write_key(DATA_CLASS, SCOPE, "ent1")
            sealer = Sealer(keyring, "ent1")
            metas = aux._seal(sealer, Path(tmp), "ent", index.arrays)
            opened = EntityIndex.from_arrays(aux._open(sealer, Path(tmp), metas), index.meta)
        ok = index.visible(["mail:a"], [])
        for term in ("smith", "acme sop", "alias2"):
            self.assertEqual(opened.match([term], ok, alias_forms=["ALIAS2", "x"]),
                             index.match([term], ok, alias_forms=["ALIAS2", "x"]))
        # an alias holding the separator is not split into two aliases
        self.assertEqual([r for r in index.match([], ok, alias_forms=["x"])], [])

    def test_threshold_compares_float4_to_the_double_like_postgres(self):
        """A float4 similarity of 9/20 is 0.4499999881 < 0.45: Postgres does not match it."""
        from operating.sealed_search import kernel
        from operating.sealed_search.entities import EntityIndex
        index = EntityIndex([("e1", "x", "acme soap", [], "mail:a", [])], ["pii"])
        at = lambda *a, **k: np.full(len(a[2]), np.float32(0.45), dtype=np.float32)
        with mock.patch.object(kernel, "word_similarity_many", at):
            self.assertEqual(index.match(["acme"], index.visible(["mail:a"], [])), [])
        at2 = lambda *a, **k: np.full(len(a[2]), np.float32(0.4500001), dtype=np.float32)
        with mock.patch.object(kernel, "word_similarity_many", at2):
            self.assertEqual(len(index.match(["acme"], index.visible(["mail:a"], []))), 1)

    def test_batch_encoding_equals_the_per_text_encoding(self):
        from operating.sealed_search import kernel
        rng = np.random.default_rng(4)
        alphabet = list("aBz09 _-.,éÖ\u00df\t")
        texts = ["".join(rng.choice(alphabet, size=int(rng.integers(0, 50)))) for _ in range(400)]
        texts += ["", "a", "A b", "  x  ", "word", "Re: PO-106001 / Croda_ltd"]
        seq, offs, wide = kernel.encode_many(texts)
        ref_wide: dict = {}
        for k, t in enumerate(texts):
            want = kernel._py_codes(t, ref_wide)
            got = seq[offs[k]:offs[k + 1]].tolist()
            # non-ASCII trigram codes are ids in two different dicts: compare their structure
            norm = lambda cs, d: [(c >> 2 if (c >> 2) < kernel._WIDE else "w", c & 3) for c in cs]
            self.assertEqual(norm(got, wide), norm(want, ref_wide), repr(t))

    def test_entity_matches_equal_brute_force_and_respect_the_reader(self):
        from operating.sealed_search import trigram
        from operating.sealed_search.entities import EntityIndex
        rng = np.random.default_rng(9)
        names = ["acme soap", "hamilton warehouse", "smith jones", "petra", "azelis canada",
                 "jon smith", None, "croda inc"]
        rows = [(f"e{i}", "party", names[i % len(names)], [f"ALIAS{i % 5}", "x y"],
                 ["mail:a", "teams:t"][i % 2], ["pii"] if i % 7 == 0 else [])
                for i in range(60)]
        index = EntityIndex(rows, ["finance", "pii"])
        for allowed, held in ((["mail:a", "teams:t"], ["pii"]), (["teams:t"], [])):
            ok = index.visible(allowed, held)
            for term in ("smith", "hamiltn", "acme sop", "zzz", "alias3"):
                got = {(t, e, a, round(w, 6), round(s, 6)) for t, e, _x, w, s, a in
                       index.match([term], ok, alias_forms=["ALIAS3"])}
                want = set()
                for i, (eid, _ty, name, alias, key, mk) in enumerate(rows):
                    if key not in allowed or not set(mk) <= set(held):
                        continue
                    for arm, text in (("name", name), ("alias", trigram.alias_text(alias))):
                        if text is None:
                            continue
                        w = trigram.word_similarity(term, text)
                        if w >= 0.45:
                            want.add((term, eid, arm, round(w, 6),
                                      round(trigram.word_similarity(term, text, True), 6)))
                    if "ALIAS3" in alias:
                        want.add(("alias", eid, "exact", 1.0, 1.0))
                self.assertEqual(got, want, (allowed, term))


class CandidateIndexTest(unittest.TestCase):
    """ILIKE candidates are a superset of Postgres's match (here: a reference ILIKE in Python
    over the same values), say "all" when they cannot narrow, and refuse an unknown column."""

    def test_never_a_miss(self):
        import re as _re
        from operating.sealed_search import candidates as cd
        values = ["Invoice 1060 overdue", "INVOICE paid", "Straße Müller", "strasse muller",
                  "Café order", "cafe ORDER #12", "re: delivery_note", "100% done", None, "",
                  "Ünïcödé façade", "facade"]
        rows = [(f"h{i}", v) for i, v in enumerate(values)]
        ci = cd.ColumnIndex.build("biz.emails.subject", rows,
                                  {"column": cd.WRITE_STAMP, "snapshot": "10:10:"})
        index = cd.CandidateIndex({"biz.emails.subject": ci})

        def ilike(value, pattern):   # Postgres ILIKE: lower() both, % and _ wildcards, \\ escape
            rx, i = "", 0
            while i < len(pattern):
                ch = pattern[i]
                if ch == "\\" and i + 1 < len(pattern):
                    rx += _re.escape(pattern[i + 1])
                    i += 2
                    continue
                rx += ".*" if ch == "%" else "." if ch == "_" else _re.escape(ch)
                i += 1
            return value is not None and _re.fullmatch(rx, value, _re.S | _re.I) is not None

        for pattern in ("%invoice%", "%INVOICE 10%", "%straße%", "%Müller%", "%café%",
                        "%facade%", "%façade%", "%delivery\\_note%", "%100\\%%", "%ab%",
                        "%a_b%", "invoice%", "%nothing here%", "%ORDER #1_%"):
            got = index.candidates("biz.emails", "subject", pattern)
            truth = {f"h{i}" for i, v in enumerate(values) if ilike(v, pattern)}
            if got["status"] == "all":
                continue
            self.assertTrue(truth <= set(got.get("handles") or []), (pattern, got))
        self.assertEqual(index.candidates("biz.emails", "subject", "%ab%")["status"], "all")
        self.assertEqual(index.candidates("biz.emails", "subject", "%zzzq%")["status"], "none")
        with self.assertRaises(KeyError):
            index.candidates("biz.emails", "said", "%x%")
        with self.assertRaises(cd.BadPattern):
            index.candidates("biz.emails", "subject", "abc\\")


class CandidateCutoffTest(unittest.TestCase):
    """Design review M5, on a real Postgres: a row written after the build (a late capture
    with an old item date, a text filled in later by an UPDATE that keeps the record version,
    a transaction open during the build that commits after it) is past the cut-off, so the
    caller's ``handle = ANY(candidates) OR recheck_sql(as_of)`` + ILIKE equals a plain ILIKE."""

    def test_rows_written_after_the_build_are_found(self):
        from operating.sealed_search import candidates as cd
        try:
            from tools.gen_prisma import ScratchCluster, _pg_bindir
            import psycopg
            _pg_bindir()
        except Exception as exc:   # said, never a silent pass
            self.skipTest(f"no Postgres binaries or psycopg here: {exc}")
        with ScratchCluster() as cluster:
            dsn = cluster.dsn("postgres")
            with psycopg.connect(dsn, autocommit=True) as w:
                w.execute("CREATE SCHEMA biz")
                w.execute("CREATE TABLE biz.emails (handle text PRIMARY KEY, subject text, "
                          "said text, received_at timestamptz, ver bigint)")
                for stmt in cd.write_stamp_sql("biz.emails"):
                    w.execute(stmt)
                for i in range(60):
                    w.execute("INSERT INTO biz.emails VALUES (%s, %s, %s, now() - "
                              "interval '1 day', %s)", (f"m{i}", f"order {i} shipped",
                                                        "invoice 1060 attached" if i % 7 == 0
                                                        else "hello", i))
                w.execute("UPDATE biz.emails SET said = NULL WHERE handle = 'm1'")
                open_tx = psycopg.connect(dsn)          # begun before the build, commits after
                open_tx.execute("INSERT INTO biz.emails VALUES ('early', 'x', 'invoice 1060 "
                                "early', now() - interval '30 days', 2)")
                with psycopg.connect(dsn, autocommit=True) as r:
                    index = cd.CandidateIndex.build_from(r, ["biz.emails.said"],
                                                         log=lambda m: None)
                open_tx.commit()
                open_tx.close()
                # after the build: a late capture dated last month, and a body filled in on an
                # existing row keeping its version (teams_text.apply_fields does this)
                w.execute("INSERT INTO biz.emails VALUES ('late', 'y', 'Invoice 1060 late', "
                          "now() - interval '40 days', 3)")
                w.execute("UPDATE biz.emails SET said = 'invoice 1060 filled' "
                          "WHERE handle = 'm1'")
                w.execute("UPDATE biz.emails SET said = 'nothing' WHERE handle = 'm0'")
                for pattern in ("%invoice 1060%", "%INVOICE%", "%filled%", "%zzz%"):
                    got = index.candidates("biz.emails", "said", pattern)
                    self.assertIn(got["status"], ("some", "none", "all"))
                    truth = {h for (h,) in w.execute(
                        "SELECT handle FROM biz.emails WHERE said ILIKE %s", (pattern,))}
                    if got["status"] == "all":
                        continue
                    cond = cd.recheck_sql(got["as_of"], "e")
                    found = {h for (h,) in w.execute(
                        f"SELECT handle FROM biz.emails e WHERE (e.handle = ANY(%s) OR {cond}) "
                        "AND e.said ILIKE %s", (got.get("handles") or [], pattern))}
                    self.assertEqual(found, truth, pattern)
                    item_time = {h for (h,) in w.execute(   # the old cut-off: misses rows
                        "SELECT handle FROM biz.emails e WHERE (e.handle = ANY(%s) OR "
                        "e.received_at > now() - interval '1 hour') AND e.said ILIKE %s",
                        (got.get("handles") or [], pattern))}
                    if pattern == "%invoice 1060%":
                        self.assertTrue({"late", "early", "m1"} <= truth)
                        self.assertFalse({"late", "early"} <= item_time)
                # the follower (delta segments): the rows written since become a part, the
                # cut-off moves, the recheck covers nothing of them, the answers stay supersets
                import types as _types
                from operating.sealed_search import delta
                holder = _types.SimpleNamespace(candidate_index=index)
                follower = delta.Follower(holder, lambda: psycopg.connect(dsn))
                follower.ensure()
                follower._conn.close()
                col = index.columns["biz.emails.said"]
                self.assertEqual(len(col.parts), 2)
                for pattern in ("%invoice 1060%", "%INVOICE%", "%filled%", "%zzz%", "%nothing%"):
                    got = index.candidates("biz.emails", "said", pattern)
                    truth = {h for (h,) in w.execute(
                        "SELECT handle FROM biz.emails WHERE said ILIKE %s", (pattern,))}
                    if got["status"] == "all":
                        continue
                    cond = cd.recheck_sql(got["as_of"], "e")
                    self.assertEqual(w.execute(f"SELECT count(*) FROM biz.emails e WHERE {cond}"
                                               ).fetchone()[0], 0)
                    self.assertTrue(truth <= set(got.get("handles") or []), pattern)
        for bad in ({"column": "received_at", "snapshot": "1:2:"}, "2026-11-23",
                    {"column": cd.WRITE_STAMP, "snapshot": "1:2:'; DROP"}):
            with self.assertRaises(ValueError):
                cd.recheck_sql(bad)


class PackedTest(unittest.TestCase):
    def test_round_trip_every_list(self):
        from operating.sealed_search import packed
        rng = np.random.default_rng(2)
        lists = [np.array([], np.int64), np.array([0]), np.array([65535]), np.array([0, 65535]),
                 np.array([65534, 131069]), np.array([2 ** 32 - 1])]
        for _ in range(200):
            n = int(rng.integers(0, 300))
            step = int(rng.choice([1, 50, 70000, 3_000_000]))
            lists.append(np.unique(rng.integers(0, max(1, n * step), size=n)))
        starts = np.zeros(len(lists) + 1, dtype=np.int64)
        np.cumsum([len(x) for x in lists], out=starts[1:])
        enc = packed.encode(starts, np.concatenate(lists))
        p = packed.Packed(**enc)
        for k, want in enumerate(lists):
            np.testing.assert_array_equal(p.get(k), want)
        np.testing.assert_array_equal(p.all(), np.concatenate(lists))
        with self.assertRaises(ValueError):
            packed.encode(np.array([0, 2]), np.array([5, 3]))
