"""The sealed search index in memory: the ``search.chunks`` retrievers ``dense`` and ``bm25``
answered from arrays opened from sealed files at start (``sealed``), with the reader's
permission predicate (``audience_key = ANY(allowed) AND markings <@ held``) applied to every
row BEFORE any rank or cut, exactly as the SQL retrievers do.

Memory (measured per build, ``SealedIndex.memory()``): per chunk its unit, markings, kind,
item and word count; per embedded chunk its 1024 sign bits (128 bytes); per (chunk, word) one
int32 chunk number and one byte of term frequency. Full-precision vectors are NOT held: they
stay in a sealed per-row file and only a candidate's row is opened, to re-rank by exact cosine.

* ``dense``: Hamming distance of the sign bits over EVERY readable embedded chunk (no graph, no
  walk: a one-mailbox reader gets its exact nearest, where an HNSW walk filtered afterwards
  does not), the ``rerank`` nearest re-ranked by the exact cosine of their sealed halfvec rows,
  then the SQL retriever's own shape: ``DEEP`` x limit best, at most ``PER_ITEM`` per item,
  ties by chunk id (past ``DEEP`` x limit when the grouping below needs more rows, so a long
  run never shortens the list); then near-identical meaning counts as one item: walking best
  first, a row whose exact cosine to an earlier group's first row is at least ``NEAR_COS``
  joins that group (the earliest such), and a group keeps ``GROUP_CAP`` (1) rows; ``limit``
  rows, still best first.
  Why: the exact nearest of a question include runs of near-identical chunks of distinct
  items (one task logged weekly, one bot reminder, one mail quoted down a thread); judged on
  real questions they crowded out the varied rows today's approximate walk returned
  (docs/sealed-search.md 4.9). Rows are moved past, never hidden from the other lists.
* ``bm25``: Okapi BM25 (k1 1.2, b 0.75) with OR semantics over the readable rows: N, avgdl and
  every lexeme's df counted exactly over the readable rows (no sample, no statistics estimate,
  no candidate cap), the retriever's own rule that a lexeme in more than COMMON_SHARE of the
  readable rows is left out while rarer ones remain, at most PER_ITEM per item.

Inputs fail closed: a vector of another model or dimension, a lexeme list that is not text, an
index that does not hold a scope's kinds vocabulary raise ``IndexInputError`` (never an empty
list that would read as "nothing found").
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from operating.sealed_search.packed import Packed, TfNibbles, VarPacked
from operating.sealed_search.sealed import RecordReader, Sealer

BM25_K1, BM25_B = 1.2, 0.75
COMMON_SHARE = 0.25
COMMON_MIN_ROWS = 1000
PER_ITEM = 2
DEEP = 4
# Near-identical meaning (docs/sealed-search.md 4.9): the lowest cosine at which most pairs among
# real questions' 30 nearest rows are one text with digits ignored (chunking.dedup's shingle
# Jaccard >= NEAR_JACCARD): 0.98-0.99 61%, 0.99-1 79%, against 48% at 0.97-0.98 (3,475 pairs).
NEAR_COS = 0.98
# rows kept per near-identical group: judged on 34 sampled items where one and two differ
# (docs 4.9): one per group 19 wins / 8 ties / 6 losses against today, two 14 / 9 / 10
GROUP_CAP = 1
# The word list is the documented definition (bm25-exact-1210): every readable row holding a
# query lexeme ranked with exact statistics. "today" (the database's candidate rules, a cut of
# a frequent word's rows to 2,000 in disk order) stays for comparisons only.
BM25_MODE = "exact"
RARE_CAP = 2000           # retrievers.RARE_CAP
COMMON_ELEMS = 1000       # Postgres keeps this many most-common lexemes of tsv (statistics target 100)
BM25_POOL = 200           # retrievers.BM25_POOL
FUZZY_THRESHOLD = 0.5     # retrievers.FUZZY_THRESHOLD (pg_trgm.word_similarity_threshold)
FUZZY_POOL = 3000         # retrievers.FUZZY_POOL: rows scored, read in table order
DEFAULT_RERANK = 4000      # measured: every latency cell at or below today (docs 4.1)
_THREADS = max(1, min(16, os.cpu_count() or 1))
# What the fuzzy list (chunk headers) and the meaning list (sign bits, vectors) add; a process
# loaded ``words_only`` serves the word list alone and never opens them (bm25-exact-1210:
# 5.0 of the full 8.6 GB index on the 11.7M-chunk copy).
_HEADER_ARRAYS = ("doc_hdr", "trg_hash", "trg_blob", "trg_offs", "hdr_z", "hdr_z_offs")


# Readers' scope masks kept between delta segments (one bool and one float per chunk set:
# about 12 MB each on 11.7M chunks); 256 could hold 3 GB past the process's measured size.
MASK_CACHE = 32


def _drop_cache(directory: Path) -> None:
    """The sealed files' pages out of the page cache once read (they are ciphertext, and a
    service's cgroup is charged for them: 2 GB above what the process holds on the box)."""
    for f in Path(directory).iterdir():
        try:
            fd = os.open(f, os.O_RDONLY)
        except OSError:
            continue
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass   # a cache hint only: the index is loaded either way
        finally:
            os.close(fd)


def _words_part(name: str) -> bool:
    return not (name in _HEADER_ARRAYS or name.startswith("tp_") or name == "codes")
_BLOCK = 1 << 16          # code rows per block (8 MB of xor buffer per thread)


class IndexInputError(ValueError):
    pass


def lexeme_hash(lexeme: str) -> int:
    return int.from_bytes(hashlib.blake2b(lexeme.encode("utf-8"), digest_size=8).digest(),
                          "little") >> 1   # int64-safe


def item_hash(item: str) -> int:
    return int.from_bytes(hashlib.blake2b(item.encode("utf-8"), digest_size=8,
                                          person=b"plx-item").digest(), "little") >> 1


def sign_bits(vectors: np.ndarray) -> np.ndarray:
    """pgvector's ``binary_quantize``: bit i is 1 where component i > 0, packed 8 per byte."""
    return np.packbits(np.asarray(vectors) > 0, axis=-1)


class RWLock:
    """Many readers or one writer (a delta segment going in); a waiting writer goes before
    readers that arrive after it."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting = 0

    class _Hold:
        def __init__(self, enter: Any, leave: Any) -> None:
            self.enter, self.leave = enter, leave

        def __enter__(self) -> None:
            self.enter()

        def __exit__(self, *exc: Any) -> None:
            self.leave()

    def read(self) -> "RWLock._Hold":
        def enter() -> None:
            with self._cv:
                while self._writer or self._waiting:
                    self._cv.wait()
                self._readers += 1

        def leave() -> None:
            with self._cv:
                self._readers -= 1
                self._cv.notify_all()
        return self._Hold(enter, leave)

    def write(self) -> "RWLock._Hold":
        def enter() -> None:
            with self._cv:
                self._waiting += 1
                while self._writer or self._readers:
                    self._cv.wait()
                self._waiting -= 1
                self._writer = True

        def leave() -> None:
            with self._cv:
                self._writer = False
                self._cv.notify_all()
        return self._Hold(enter, leave)


class MemoryVectors:
    """A delta segment's full vectors, held in the process's (locked) memory: rows of
    dim * 2 bytes, read as ``RecordReader.read_array`` reads a sealed file's."""

    def __init__(self, rows: np.ndarray):
        self.rows = np.ascontiguousarray(rows, dtype=np.uint8)

    def prefetch(self, rows: Sequence[int]) -> None:
        return None

    def read_array(self, rows: Sequence[int]) -> np.ndarray:
        idx = np.asarray(rows, dtype=np.int64)
        if len(idx) and (idx.min() < 0 or idx.max() >= self.rows.shape[0]):
            raise IndexInputError("a vector row outside the delta segment")
        return self.rows[idx]


class GlobalLexicon:
    """One lexicon for every segment of a words-only build (``build.global_lexicon``): each
    distinct lexeme's hash and text once. A lexeme is in the index only if its text is here;
    the build checked that no two lexemes share a hash, so a segment's hash then names it."""

    def __init__(self, g_hash: np.ndarray, g_blob: np.ndarray, g_offs: np.ndarray):
        self.g_hash, self.g_blob, self.g_offs = g_hash, g_blob, g_offs

    @property
    def nbytes(self) -> int:
        return self.g_hash.nbytes + self.g_blob.nbytes + self.g_offs.nbytes

    def has(self, lexeme: str, h: int) -> bool:
        k = int(np.searchsorted(self.g_hash, h, side="left"))
        if k >= len(self.g_hash) or int(self.g_hash[k]) != h:
            return False
        a, b = int(self.g_offs[k]), int(self.g_offs[k + 1])
        return self.g_blob[a:b].tobytes() == lexeme.encode("utf-8")


class Segment:
    """One build slice: its chunks are global numbers [doc_start, doc_start + n)."""

    def __init__(self, meta: Mapping[str, Any], arrays: Mapping[str, np.ndarray],
                 vectors: Optional[RecordReader], lexicon: Optional[GlobalLexicon] = None):
        self.meta = meta
        self.lexicon = lexicon if "lex_blob" not in arrays else None
        self.doc_start = int(meta["doc_start"])
        self.vec_start = int(meta["vec_start"])
        self.lex_hash = arrays["lex_hash"]
        if "pv_vbytes" in arrays:   # the compact form (packed.VarPacked, TfNibbles)
            self.pd = VarPacked.from_arrays(arrays, "pv_")
            self.post_tf = TfNibbles.from_arrays(arrays)
        else:
            self.pd = Packed.from_arrays(arrays, "pd_")
            self.post_tf = arrays["post_tf"]
        self.lex_start = self.pd.starts           # list k's postings: [lex_start[k], lex_start[k+1])
        # a segment of a build with one lexicon keeps only its hashes (``GlobalLexicon``)
        self.lex_blob = arrays["lex_blob"].tobytes() if self.lexicon is None else b""
        self.lex_offs = arrays["lex_offs"] if self.lexicon is None else np.zeros(1, np.uint32)
        self.vectors = vectors
        self.has_headers = "doc_hdr" in arrays
        if self.has_headers:
            self.doc_hdr = arrays["doc_hdr"]
            self.trg_hash = arrays["trg_hash"]
            self.tp = Packed.from_arrays(arrays, "tp_")
            self.trg_blob = arrays["trg_blob"].tobytes()
            self.trg_offs = arrays["trg_offs"]
            self.hdr_z = arrays["hdr_z"]
            self.hdr_z_offs = arrays["hdr_z_offs"]
            self.n_hdr = int(self.doc_hdr.max()) + 1 if len(self.doc_hdr) else 0

    def trigram_id(self, gram: str) -> int:
        h = lexeme_hash(gram)
        lo = int(np.searchsorted(self.trg_hash, h, side="left"))
        hi = int(np.searchsorted(self.trg_hash, h, side="right"))
        for k in range(lo, hi):
            if self.trg_blob[self.trg_offs[k]:self.trg_offs[k + 1]].decode("utf-8") == gram:
                return k
        return -1

    def trigram_headers(self, k: int) -> np.ndarray:
        return self.tp.get(k)

    def headers(self, hs: np.ndarray) -> dict[int, str]:
        """The texts of these header numbers (their zlib blocks opened once each)."""
        from operating.sealed_search.build import HDR_BLOCK, unpack_header_block
        out: dict[int, str] = {}
        for blk in np.unique(np.asarray(hs) // HDR_BLOCK):
            blk = int(blk)
            n = min(HDR_BLOCK, self.n_hdr - blk * HDR_BLOCK)
            texts = unpack_header_block(
                self.hdr_z[int(self.hdr_z_offs[blk]):int(self.hdr_z_offs[blk + 1])].tobytes(), n)
            for i, t in enumerate(texts):
                out[blk * HDR_BLOCK + i] = t
        return {int(h): out[int(h)] for h in hs}

    def postings(self, lexeme: str, h: int) -> Optional[tuple[np.ndarray, np.ndarray]]:
        lo = int(np.searchsorted(self.lex_hash, h, side="left"))
        hi = int(np.searchsorted(self.lex_hash, h, side="right"))
        if self.lexicon is not None:
            # the one lexicon confirms the text; its hash then names one lexeme in the segment
            if hi == lo or not self.lexicon.has(lexeme, h):
                return None
            a, b = int(self.lex_start[lo]), int(self.lex_start[lo + 1])
            return (self.pd.get(lo) + self.doc_start,
                    self.post_tf[a:b].astype(np.float64) + 1.0)
        for k in range(lo, hi):   # the hash finds it; the stored lexeme confirms it
            if self.lex_blob[self.lex_offs[k]:self.lex_offs[k + 1]].decode("utf-8") == lexeme:
                a, b = int(self.lex_start[k]), int(self.lex_start[k + 1])
                return (self.pd.get(k) + self.doc_start,
                        self.post_tf[a:b].astype(np.float64) + 1.0)
        return None


class SealedIndex:
    def __init__(self, manifest: Mapping[str, Any], docs: Mapping[str, np.ndarray],
                 segments: Sequence[Segment], load_seconds: float = 0.0):
        self.manifest = manifest
        self.index_id = manifest["index_id"]
        self.embed_model = manifest["embed_model"]
        self.dim = int(manifest["dim"])
        self.units = {k: i for i, k in enumerate(manifest["units"])}
        self.markings = {m: i for i, m in enumerate(manifest["markings"])}
        self.kinds = {k: i for i, k in enumerate(manifest["kinds"])}
        self.doc_unit = docs["doc_unit"]
        self.doc_marks = docs["doc_marks"]
        self.doc_kind = docs["doc_kind"]
        self.doc_item = docs["doc_item"]
        self.doc_len = docs["doc_len"]
        # a bytearray (a delta appends to it): a loaded one is kept as is, never copied
        blob = docs["id_blob"]
        self.id_blob = blob if isinstance(blob, bytearray) else bytearray(blob.tobytes())
        self.id_offs = docs["id_offs"]
        self.words_only = "codes" not in docs
        self.codes = (np.zeros((0, max(1, self.dim // 64)), dtype=np.uint64) if self.words_only
                      else docs["codes"].view(np.uint64).reshape(-1, docs["codes"].shape[1] // 8))
        self.vec_doc = docs["vec_doc"] if not self.words_only else np.zeros(0, dtype=np.int64)
        self.segments = list(segments)
        self.seg_vec_starts = np.array([s.vec_start for s in self.segments], dtype=np.int64)
        self.n_docs = int(self.doc_unit.shape[0])
        self.load_seconds = load_seconds
        self._masks: dict[tuple, tuple[np.ndarray, np.ndarray, int, float]] = {}
        self._lock = threading.Lock()
        self._local = threading.local()
        self._pool = ThreadPoolExecutor(max_workers=_THREADS)
        # delta segments (``extend``): a doc a later write replaced or deleted is not alive
        # (None: every doc); a delta's growing arrays keep spare room (``_grow``)
        self.alive: Optional[np.ndarray] = None
        self._room: dict[str, np.ndarray] = {}
        self._id_hash: Optional[np.ndarray] = None
        self._id_order: Optional[np.ndarray] = None
        self.rw = RWLock()
        self.cutoff = manifest.get("cutoff")

    # ---------------------------------------------------------------------------- loading
    @classmethod
    def load(cls, directory: Path, keyring: Any, threads: int = _THREADS, *,
             words_only: bool = False) -> "SealedIndex":
        """Open every sealed array into memory (nothing plaintext is written anywhere).
        ``words_only``: the word list's arrays alone (no headers, sign bits or vectors)."""
        started = time.perf_counter()
        directory = Path(directory)
        head = json.loads((directory / "index.json").read_text("utf-8"))
        sealer = Sealer(keyring, head["index_id"])
        manifest = sealer.read_json(directory / "manifest.sealed", "manifest")
        if manifest.get("index_id") != head["index_id"]:
            raise IndexInputError("manifest of another index")
        if manifest.get("words_only") and not words_only:
            # no vectors or headers in it: a full process would answer those lists empty
            raise IndexInputError("a words-only index loads only words_only")
        lexicon = None
        if words_only and manifest.get("lexicon"):
            lx = {k: sealer.read_array(directory, m, 1) for k, m in manifest["lexicon"].items()}
            lexicon = GlobalLexicon(lx["g_hash"], lx["g_blob"], lx["g_offs"])

        def wanted(name: str) -> bool:
            if words_only and not _words_part(name):
                return False
            return not (lexicon is not None and name in ("lex_blob", "lex_offs"))

        # every per-doc array filled in place (no list of parts then a copy of them), and at
        # most ``threads`` sealed arrays open at once: the start's peak stays near what is held
        names = ("doc_unit", "doc_marks", "doc_kind", "doc_item", "doc_len")
        n_docs = int(manifest["n_docs"])
        code_parts: list[np.ndarray] = []
        docs: dict[str, np.ndarray] = {}
        # the chunk ids' bytes in one buffer sized from the manifest, filled segment by segment
        id_blob = bytearray(sum(int(np.prod(seg["arrays"]["id_blob"]["shape"]))
                                for seg in manifest["segments"]))
        id_offs = np.empty(n_docs + 1, dtype=np.int64)
        vec_parts: list[np.ndarray] = []
        segments = []
        blob_base = 0
        at = 0
        with ThreadPoolExecutor(max_workers=threads) as pool:
            for seg in manifest["segments"]:
                jobs = {name: pool.submit(sealer.read_array, directory, meta, 1)
                        for name, meta in seg["arrays"].items() if wanted(name)}
                arrays = {name: job.result() for name, job in jobs.items()}
                n = int(arrays["doc_unit"].shape[0])
                for name in names:
                    a = arrays[name]
                    if name not in docs:
                        docs[name] = np.empty((n_docs,) + a.shape[1:], dtype=a.dtype)
                    docs[name][at:at + n] = a
                    arrays.pop(name)
                if not words_only:   # one row per vector, not per doc
                    code_parts.append(arrays.pop("codes"))
                    vec_parts.append(arrays.pop("vec_doc").astype(np.int64)
                                     + int(seg["doc_start"]))
                ids = arrays.pop("id_blob")
                id_blob[blob_base:blob_base + len(ids)] = ids.tobytes()
                # each slice's offsets start at 0 and end at its blob length: drop the end, shift
                id_offs[at:at + n] = arrays.pop("id_offs")[:-1].astype(np.int64) + blob_base
                blob_base += int(ids.shape[0])
                del ids
                at += n
                vectors = (RecordReader(sealer, directory, [seg["vectors"]])
                           if seg.get("vectors") and not words_only else None)
                segments.append(Segment(seg, arrays, vectors, lexicon))
        if at != n_docs:
            raise IndexInputError("the opened index does not hold the rows its manifest names")
        _drop_cache(directory)
        id_offs[n_docs] = blob_base
        docs["id_offs"] = id_offs
        docs["id_blob"] = id_blob
        if not words_only:
            docs["vec_doc"] = np.concatenate(vec_parts) if vec_parts else np.zeros(0, np.int64)
            docs["codes"] = np.concatenate(code_parts)
        if not manifest["segments"]:
            raise IndexInputError("an index without segments")
        index = cls(manifest, docs, segments, time.perf_counter() - started)
        if index.n_docs != int(manifest["n_docs"]) or index.id_offs.shape[0] != index.n_docs + 1:
            raise IndexInputError("the opened index does not hold the rows its manifest names")
        return index

    def memory(self) -> dict[str, int]:
        posting = sum(s.pd.nbytes() + s.post_tf.nbytes for s in self.segments)
        lexicon = sum(s.lex_hash.nbytes + len(s.lex_blob) + s.lex_offs.nbytes
                      for s in self.segments)
        shared = {id(s.lexicon): s.lexicon for s in self.segments if s.lexicon is not None}
        lexicon += sum(g.nbytes for g in shared.values())
        docs = sum(a.nbytes for a in (self.doc_unit, self.doc_marks, self.doc_kind,
                                      self.doc_item, self.doc_len, self.id_offs)) + len(self.id_blob)
        headers = sum(s.doc_hdr.nbytes + s.trg_hash.nbytes
                      + s.hdr_z.nbytes + s.hdr_z_offs.nbytes
                      + len(s.trg_blob) + s.trg_offs.nbytes
                      + s.tp.nbytes() for s in self.segments if s.has_headers)
        posting += headers
        return {"headers": headers, "postings": posting - headers, "lexicon": lexicon, "docs": docs,
                "codes": self.codes.nbytes + self.vec_doc.nbytes,
                "total": posting + lexicon + docs + self.codes.nbytes + self.vec_doc.nbytes}

    # ---------------------------------------------------------------------------- delta
    def _grow(self, name: str, more: np.ndarray) -> None:
        """``self.<name>`` with ``more`` appended, in a buffer with spare room (a quarter of
        the size at each move), so a delta of a few rows copies only those rows."""
        cur = getattr(self, name)
        n, k = cur.shape[0], more.shape[0]
        room = self._room.get(name)
        if room is None or room.shape[0] < n + k:
            room = np.empty((max(n + k, int((n + k) * 1.25) + 1024), *cur.shape[1:]),
                            dtype=cur.dtype)
            room[:n] = cur
            self._room[name] = room
        room[n:n + k] = more
        setattr(self, name, room[:n + k])

    def _docs_of(self, ids: Sequence[str]) -> np.ndarray:
        """The docs (any alive state) whose chunk id is one of ``ids``: a hash of every id,
        made on first use (this process's own ``hash``; each hit confirmed by its id)."""
        if self._id_hash is None or len(self._id_hash) != self.n_docs:
            blob, offs = memoryview(self.id_blob), self.id_offs   # no copy of the ids
            hashes = np.fromiter((hash(bytes(blob[offs[d]:offs[d + 1]]))
                                  for d in range(self.n_docs)),
                                 dtype=np.int64, count=self.n_docs)
            self._id_order = np.argsort(hashes, kind="stable").astype(np.int32)
            self._id_hash = hashes[self._id_order]
        out = []
        for cid in dict.fromkeys(ids):
            h = hash(cid.encode("utf-8"))
            lo = int(np.searchsorted(self._id_hash, h, side="left"))
            hi = int(np.searchsorted(self._id_hash, h, side="right"))
            out += [int(d) for d in self._id_order[lo:hi] if self.chunk_id(int(d)) == cid]
        return np.array(sorted(out), dtype=np.int64)

    def extend(self, arrays: Mapping[str, np.ndarray], vectors: np.ndarray, *,
               gone: Sequence[str], units: Sequence[str], kinds: Sequence[str],
               cutoff: Mapping[str, Any]) -> dict[str, int]:
        """One delta segment (``delta.ChunkFollower``): the docs of every chunk id in ``gone``
        (deleted since) or in the segment (rewritten since) are no longer alive, the segment's
        chunks become docs ``n_docs ..`` (its arrays as ``build.SegmentWriter.arrays``, its
        full vectors in memory), and the units and kinds the segment was written with (this
        index's, extended at the end) replace the manifest's. Call under ``rw.write()``."""
        if list(units[:len(self.units)]) != list(self.manifest["units"]) or \
                list(kinds[:len(self.kinds)]) != list(self.manifest["kinds"]):
            raise IndexInputError("a delta's units or kinds do not extend this index's")
        n_new = int(arrays["doc_unit"].shape[0])
        start = time.perf_counter()
        new_ids = [arrays["id_blob"][arrays["id_offs"][d]:arrays["id_offs"][d + 1]]
                   .tobytes().decode("utf-8") for d in range(n_new)]
        kill = self._docs_of([*gone, *new_ids]) if self.n_docs else np.zeros(0, np.int64)
        if self.alive is None:
            self.alive = np.ones(self.n_docs, dtype=bool)
        dropped = int(self.alive[kill].sum()) if len(kill) else 0
        self.alive[kill] = False
        if not n_new:
            self._after_extend(cutoff, units, kinds)
            return {"dropped": dropped, "added": 0}
        meta = {"name": f"d{len(self.segments):04d}", "doc_start": self.n_docs,
                "vec_start": int(self.codes.shape[0]), "n_docs": n_new, "delta": True}
        if self.words_only:   # the word list's arrays alone, as loaded
            seg = Segment(meta, {k: v for k, v in arrays.items() if _words_part(k)}, None)
        else:
            seg = Segment(meta, arrays, MemoryVectors(vectors))
        for name in ("doc_unit", "doc_marks", "doc_kind", "doc_item", "doc_len"):
            self._grow(name, np.asarray(arrays[name], dtype=getattr(self, name).dtype))
        if not self.words_only:
            self._grow("vec_doc", arrays["vec_doc"].astype(np.int64) + self.n_docs)
            self._grow("codes", np.ascontiguousarray(arrays["codes"]).view(np.uint64)
                       .reshape(-1, self.codes.shape[1]))
        if not isinstance(self.id_blob, bytearray):
            self.id_blob = bytearray(self.id_blob)
        base = len(self.id_blob)
        self.id_blob += arrays["id_blob"].tobytes()
        # the old end offset is the new segment's first start (``base``)
        self._grow("id_offs", arrays["id_offs"][1:].astype(np.int64) + base)
        self._grow("alive", np.ones(n_new, dtype=bool))
        self.segments.append(seg)
        self.seg_vec_starts = np.array([s.vec_start for s in self.segments], dtype=np.int64)
        self.n_docs += n_new
        if self._id_hash is not None:   # the new ids hashed in (no full re-hash)
            hs = np.array([hash(i.encode("utf-8")) for i in new_ids], dtype=np.int64)
            all_h = np.concatenate([self._id_hash, hs])
            all_d = np.concatenate([self._id_order, np.arange(meta["doc_start"], self.n_docs,
                                                               dtype=np.int32)])
            order = np.argsort(all_h, kind="stable")
            self._id_hash, self._id_order = all_h[order], all_d[order]
        self._after_extend(cutoff, units, kinds)
        return {"dropped": dropped, "added": n_new,
                "ms": round((time.perf_counter() - start) * 1000, 1)}

    def _after_extend(self, cutoff: Mapping[str, Any], units: Sequence[str],
                      kinds: Sequence[str]) -> None:
        self.manifest = {**self.manifest, "units": list(units), "kinds": list(kinds),
                         "n_docs": self.n_docs, "cutoff": dict(cutoff)}
        self.units = {k: i for i, k in enumerate(units)}
        self.kinds = {k: i for i, k in enumerate(kinds)}
        self.cutoff = dict(cutoff)
        with self._lock:
            self._masks.clear()
        self.__dict__.pop("_floor", None)   # the statistics of the table as it is now

    # ---------------------------------------------------------------------------- scope
    def chunk_id(self, doc: int) -> str:
        return self.id_blob[self.id_offs[doc]:self.id_offs[doc + 1]].decode("utf-8")

    def scope_mask(self, scope: Mapping[str, Any]) -> tuple[np.ndarray, np.ndarray, int, float]:
        """(readable chunk mask, readable vector mask, N, avgdl) of a reader's scope: the SQL
        predicate ``audience_key = ANY(allowed) AND markings <@ held`` [AND kind = ANY(kinds)]."""
        allowed, held = scope.get("allowed"), scope.get("held")
        kinds = scope.get("kinds")
        if not isinstance(allowed, (list, tuple)) or not isinstance(held, (list, tuple)) \
                or not all(isinstance(x, str) for x in [*allowed, *held]) \
                or (kinds is not None and (not isinstance(kinds, (list, tuple))
                                           or not all(isinstance(x, str) for x in kinds))):
            raise IndexInputError("a scope is lists of allowed keys, held markings and kinds")
        key = (tuple(sorted(set(allowed))), tuple(sorted(set(held))),
               None if kinds is None else tuple(sorted(set(kinds))))
        with self._lock:
            hit = self._masks.get(key)
        if hit is not None:
            return hit
        unit_ok = np.zeros(max(len(self.units), 1), dtype=bool)
        for k in allowed:
            if k in self.units:
                unit_ok[self.units[k]] = True
        held_bits = 0
        for m in held:
            if m in self.markings:
                held_bits |= 1 << self.markings[m]
        mask = unit_ok[self.doc_unit] & ((self.doc_marks & np.uint8(~held_bits & 0xFF)) == 0)
        if self.alive is not None:   # replaced or deleted since (a delta segment)
            mask &= self.alive
        if kinds is not None:
            kind_ok = np.zeros(max(len(self.kinds), 1), dtype=bool)
            for k in kinds:
                if k in self.kinds:
                    kind_ok[self.kinds[k]] = True
            mask &= kind_ok[self.doc_kind]
        n = int(mask.sum())
        avgdl = float(self.doc_len[mask].mean()) if n else 1.0
        got = (mask, mask[self.vec_doc], n, max(avgdl, 1.0) if n else 1.0)
        with self._lock:
            if len(self._masks) > MASK_CACHE:
                self._masks.clear()
            self._masks[key] = got
        return got

    # ---------------------------------------------------------------------------- shared
    def _shape(self, docs: np.ndarray, scores: np.ndarray, limit: int, deep: Optional[int]
               ) -> list[tuple[str, float]]:
        """The retriever's cut: best first, ties by chunk id; ``deep`` best (dense: the SQL
        LIMIT before the per-item filter); at most PER_ITEM per item; ``limit`` rows."""
        return [(cid, s) for cid, s, _i in self._shape_at(docs, scores, limit, deep)]

    def _shape_at(self, docs: np.ndarray, scores: np.ndarray, limit: int, deep: Optional[int]
                  ) -> list[tuple[str, float, int]]:
        """``_shape`` with each kept row's position in ``docs``."""
        rows = [(self.chunk_id(int(d)), float(s), int(self.doc_item[int(d)]), i)
                for i, (d, s) in enumerate(zip(docs, scores))]
        rows.sort(key=lambda r: (-r[1], r[0]))
        if deep is not None:
            rows = rows[:deep]
        kept, per = [], {}
        for cid, s, item, i in rows:
            if per.get(item, 0) < PER_ITEM:
                per[item] = per.get(item, 0) + 1
                kept.append((cid, s, i))
                if len(kept) >= limit:
                    break
        return kept

    # ---------------------------------------------------------------------------- dense
    def _query(self, vector: Sequence[float], model: str) -> np.ndarray:
        if model != self.embed_model:
            raise IndexInputError(f"the index holds {self.embed_model} vectors, not {model}")
        q = np.asarray(vector, dtype=np.float32)
        if q.shape != (self.dim,) or not np.all(np.isfinite(q)) or not np.any(q):
            raise IndexInputError(f"a query vector is {self.dim} finite numbers, not all zero")
        return q

    def nearest_codes(self, q: np.ndarray, readable: np.ndarray, r: int) -> np.ndarray:
        """Every readable embedded chunk whose sign-bit Hamming distance to ``q`` is at most the
        smallest distance that admits ``r`` of them (ties at that distance all kept): one pass
        over the codes in blocks, a per-block histogram, then the rows under the threshold."""
        qc = sign_bits(q).view(np.uint64)
        n = self.codes.shape[0]
        from operating.sealed_search import kernel
        so = kernel.hamming_lib()
        if n == 0:
            return np.zeros(0, np.int64)
        if so is not None and self.codes.flags.c_contiguous:
            return self._nearest_codes_c(so, np.ascontiguousarray(qc), readable, r)
        dist = np.empty(n, dtype=np.uint16)
        blocks = list(range(0, n, _BLOCK))
        hists = [None] * len(blocks)

        def part(k: int) -> None:
            a = blocks[k]
            m = min(_BLOCK, n - a)
            buf = getattr(self._local, "xor", None)
            if buf is None:
                buf = self._local.xor = np.empty((_BLOCK, self.codes.shape[1]), np.uint64)
                self._local.cnt = np.empty((_BLOCK, self.codes.shape[1]), np.uint8)
            cnt = self._local.cnt
            np.bitwise_xor(self.codes[a:a + m], qc, out=buf[:m])
            np.bitwise_count(buf[:m], out=cnt[:m])
            d = dist[a:a + m]
            cnt[:m].sum(axis=1, dtype=np.uint16, out=d)
            d[~readable[a:a + m]] = self.dim + 1
            hists[k] = np.bincount(d, minlength=self.dim + 2)

        list(self._pool.map(part, range(len(blocks))))
        cum = np.cumsum(np.sum(hists, axis=0)[:self.dim + 1])
        t = int(np.searchsorted(cum, r)) if cum[-1] > r else self.dim
        parts = list(self._pool.map(
            lambda a: np.flatnonzero(dist[a:a + _BLOCK] <= t) + a, blocks))
        return np.concatenate(parts) if parts else np.zeros(0, np.int64)

    def _nearest_codes_c(self, so: Any, qc: np.ndarray, readable: np.ndarray, r: int
                         ) -> np.ndarray:
        """``nearest_codes`` through hamming_kernel.c: one read of the codes per part (the
        call releases the GIL, so the parts run side by side), same rows."""
        n, words = self.codes.shape
        far = self.dim + 1
        dist = getattr(self._local, "dist", None)
        if dist is None or dist.shape[0] != n:
            dist = self._local.dist = np.empty(n, dtype=np.uint16)
        readable = np.ascontiguousarray(readable, dtype=np.bool_)
        step = -(-n // (_THREADS * 4))
        parts = list(range(0, n, step))
        hists = np.zeros((len(parts), far + 1), dtype=np.int64)

        def part(k: int) -> None:
            a = parts[k]
            m = min(step, n - a)
            so.hamming_hist(self.codes[a:].ctypes.data, m, words, qc.ctypes.data,
                            readable[a:].ctypes.data, far, dist[a:].ctypes.data,
                            hists[k].ctypes.data)

        list(self._pool.map(part, range(len(parts))))
        cum = np.cumsum(hists.sum(axis=0)[:far])
        t = int(np.searchsorted(cum, r)) if cum[-1] > r else self.dim
        picks = [None] * len(parts)

        def pick(k: int) -> None:
            a = parts[k]
            m = min(step, n - a)
            out = np.empty(m, dtype=np.int64)
            got = so.select_le(dist[a:].ctypes.data, m, t, a, out.ctypes.data)
            picks[k] = out[:got]

        list(self._pool.map(pick, range(len(parts))))
        return np.concatenate(picks) if picks else np.zeros(0, np.int64)

    def exact_rows(self, vec_ids: np.ndarray) -> np.ndarray:
        """The sealed halfvec rows of these vectors, opened (float16 as stored, one row each; a
        row that fails authentication raises). Each segment's rows open in one native call
        (operating.crypto.batch, the GIL released) and the segments side by side; where that
        helper is not available the rows open in Python, and then threads only add contention
        (measured 26.5 ms per 4,000-row set in one thread against 85-127 ms in 4-32). The kernel
        is asked to read every row's pages first."""
        vec_ids = np.asarray(vec_ids, dtype=np.int64)
        out = np.empty((len(vec_ids), self.dim), dtype=np.float16)
        seg_of = np.searchsorted(self.seg_vec_starts, vec_ids, side="right") - 1
        from operating.crypto import batch
        native = batch.lib() is not None
        jobs = []
        for s in np.unique(seg_of):
            pick = np.flatnonzero(seg_of == s)
            seg = self.segments[int(s)]
            rows = vec_ids[pick] - seg.vec_start
            if not native:
                seg.vectors.prefetch(rows)
            jobs.append((seg, pick, rows))

        def one(job: tuple[Any, np.ndarray, np.ndarray]) -> None:
            seg, pick, rows = job
            out[pick] = seg.vectors.read_array(rows).view("<f2").reshape(-1, self.dim)

        if native:
            list(self._pool.map(one, jobs))
        else:
            for job in jobs:
                one(job)
        return out

    def dot_norm(self, rows: np.ndarray, q: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """(row . q, |row|) of float16 rows in float32: hamming_kernel.c, or numpy where it
        cannot be built (logged by the kernel loader)."""
        from operating.sealed_search import kernel
        so = kernel.hamming_lib()
        rows = np.ascontiguousarray(rows, dtype=np.float16)
        q = np.ascontiguousarray(q, dtype=np.float32)
        if so is None:
            wide = rows.astype(np.float32)
            return wide @ q, np.linalg.norm(wide, axis=1)
        n = rows.shape[0]
        dot = np.empty(n, dtype=np.float32)
        norm = np.empty(n, dtype=np.float32)
        if n:
            so.dot_norm_f16(rows.ctypes.data, n, rows.shape[1], q.ctypes.data,
                            dot.ctypes.data, norm.ctypes.data)
        return dot, norm

    def dense(self, scope: Mapping[str, Any], vectors: Sequence[Sequence[float]], model: str,
              limit: int, *, rerank: int = DEFAULT_RERANK, collapse: bool = True,
              group_cap: int = GROUP_CAP) -> list[tuple[str, float]]:
        """Best cosine per chunk over the question vectors, best first. ``collapse`` False:
        without the near-identical grouping (measurement only, docs 4.9). With it, rows a
        group moves past are replaced from deeper in the exact ranking (the shaped window
        doubles, then the re-ranked pool grows), so a long run never shortens the list."""
        if self.words_only:
            raise IndexInputError("this process holds the word index only (words_only)")
        if not vectors:
            return []
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise IndexInputError("limit is a positive integer")
        if isinstance(group_cap, bool) or not isinstance(group_cap, int) or group_cap < 1:
            raise IndexInputError("group_cap is a positive integer")
        _mask, readable, _n, _dl = self.scope_mask(scope)
        qs = [self._query(vector, model) for vector in vectors]
        if not readable.any():
            return []
        deep = limit * DEEP
        r = max(rerank, deep)
        while True:
            pools = []
            for q in qs:
                cand = self.nearest_codes(q, readable, r)
                full = self.exact_rows(cand)
                dot, norms = self.dot_norm(full, q)
                sims = dot / (norms * float(np.linalg.norm(q)))
                pools.append((cand, sims, full, norms))
            w = deep
            while True:
                best: dict[str, float] = {}
                unit: dict[str, np.ndarray] = {}
                for cand, sims, full, norms in pools:
                    if len(sims) > w:
                        # the best ``w`` by exact cosine (ties at the cut kept)
                        floor = np.partition(sims, len(sims) - w)[len(sims) - w]
                        keep = np.flatnonzero(sims >= floor)
                    else:
                        keep = np.arange(len(sims))
                    for cid, s, i in self._shape_at(self.vec_doc[cand[keep]], sims[keep],
                                                    w if collapse else limit, w):
                        if s > best.get(cid, -2.0):
                            best[cid] = s
                            j = keep[i]
                            if collapse:
                                unit[cid] = (full[j].astype(np.float32)
                                             / (norms[j] if norms[j] > 0 else 1.0))
                ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))
                if not collapse:
                    return ranked[:limit]
                kept = self._collapse(ranked, unit, limit, group_cap)
                biggest = max(len(p[1]) for p in pools)
                if len(kept) >= limit or w >= biggest:
                    break
                w *= 2
            if len(kept) >= limit or biggest >= int(readable.sum()):
                return kept
            r *= 4      # a run longer than the re-ranked pool: rank more of the readable rows

    @staticmethod
    def _collapse(ranked: Sequence[tuple[str, float]], unit: Mapping[str, np.ndarray],
                  limit: int, group_cap: int = GROUP_CAP) -> list[tuple[str, float]]:
        """Best first; a row at cosine >= NEAR_COS to an earlier group's first row joins that
        group (the earliest such); a group keeps at most ``group_cap`` rows; ``limit`` rows."""
        kept: list[tuple[str, float]] = []
        leaders = np.empty((min(limit, len(ranked)), len(next(iter(unit.values()), ()))),
                           dtype=np.float32)
        size: list[int] = []
        for cid, s in ranked:
            v = unit[cid]
            g = None
            if size:
                near = np.flatnonzero(leaders[:len(size)] @ v >= NEAR_COS)
                g = int(near[0]) if len(near) else None
            if g is None:
                leaders[len(size)] = v
                size.append(1)
            elif size[g] < group_cap:
                size[g] += 1
            else:
                continue
            kept.append((cid, s))
            if len(kept) >= limit:
                break
        return kept

    # ---------------------------------------------------------------------------- bm25
    def _buffer(self) -> np.ndarray:
        buf = getattr(self._local, "scores", None)
        if buf is None or buf.shape[0] != self.n_docs:
            buf = self._local.scores = np.zeros(self.n_docs, dtype=np.float64)
        return buf

    def _take_scores(self) -> np.ndarray:
        """A zeroed score buffer (one per doc): the one kept between requests when free (the
        search process answers each request on a new thread, so a thread's own buffer was
        allocated and zeroed again every time: 94 MB), else a new one for this request."""
        with self._lock:
            buf = self.__dict__.pop("_spare_scores", None)
        if buf is None or buf.shape[0] != self.n_docs:
            buf = np.zeros(self.n_docs, dtype=np.float64)
        return buf

    def _give_scores(self, buf: np.ndarray) -> None:
        with self._lock:
            if "_spare_scores" not in self.__dict__ and buf.shape[0] == self.n_docs:
                self._spare_scores = buf

    def bm25(self, scope: Mapping[str, Any], lexemes: Sequence[str], limit: int,
             mode: Optional[str] = None) -> list[tuple[str, float]]:
        """``mode`` "exact" (the default, BM25_MODE): every readable row holding any lexeme
        ranked with exact statistics. "today": retrievers.bm25's old candidate rules (every
        readable row of a lexeme in at most RARE_CAP readable rows and, only when those give
        fewer than the pool, RARE_CAP rows holding every more frequent lexeme in table order),
        kept for comparisons. Judged on real questions (docs/sealed-search.md 4.5) the exact
        set won 76 and lost 53 of the fused top 10s; the cut it replaces made the list depend
        on the query plan (KNOWN-GAPS 12-10)."""
        mode = mode or BM25_MODE
        if mode not in ("today", "exact"):
            raise IndexInputError(f"unknown bm25 mode {mode!r}")
        if mode == "today":
            return self._bm25_today(scope, lexemes, limit)
        return self._bm25_exact(scope, lexemes, limit)

    def _bm25_exact(self, scope: Mapping[str, Any], lexemes: Sequence[str], limit: int
                    ) -> list[tuple[str, float]]:
        if isinstance(lexemes, str) or not all(isinstance(x, str) and x for x in lexemes):
            raise IndexInputError("lexemes are a list of non-empty strings")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise IndexInputError("limit is a positive integer")
        mask, _readable, n, avgdl = self.scope_mask(scope)
        if not lexemes or n == 0:
            return []
        lists: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for lexeme in dict.fromkeys(lexemes):
            h = lexeme_hash(lexeme)
            docs, tfs = [], []
            for seg in self.segments:
                got = seg.postings(lexeme, h)
                if got is not None:
                    keep = mask[got[0]]
                    docs.append(got[0][keep])
                    tfs.append(got[1][keep])
            if docs and sum(len(d) for d in docs):
                lists[lexeme] = (np.concatenate(docs), np.concatenate(tfs))
        present = list(lists)
        if n >= COMMON_MIN_ROWS:
            heavy = [l for l in present if len(lists[l][0]) > COMMON_SHARE * n]
            if len(heavy) < len(present):
                present = [l for l in present if l not in heavy]
        if not present:
            return []
        scores = self._take_scores()
        touched = []
        try:
            for lexeme in present:
                docs, tf = lists[lexeme]
                d = len(docs)
                idf = np.log(1 + (n - d + 0.5) / (d + 0.5))
                dl = self.doc_len[docs].astype(np.float64)
                scores[docs] += idf * tf * (BM25_K1 + 1) / (
                    tf + BM25_K1 * (1 - BM25_B + BM25_B * dl / avgdl))
                touched.append(docs)
            # every doc a lexeme touched holds a positive sum (idf > 0, tf > 0): a scan of the
            # buffer finds them sorted, where np.unique of the touched lists sorted millions
            # (1.9 s of 2.2 s for an 11-lexeme question on the 11.7M-chunk copy)
            # (a few touched docs: their sorted union is cheaper than a pass over every doc)
            total = sum(len(t) for t in touched)
            cand = (np.unique(np.concatenate(touched)) if total * 32 < self.n_docs
                    else np.flatnonzero(scores))
            vals = scores[cand].copy()
        finally:
            for docs in touched:
                scores[docs] = 0.0
            self._give_scores(scores)
        keep = vals > 0
        cand, vals = cand[keep], vals[keep]
        # every candidate is ranked; only the order of the best few needs the chunk ids: take
        # every row that scores at least the (limit * PER_ITEM * 8)-th score, ties included
        want = limit * PER_ITEM * 8
        if len(vals) > want:
            floor = np.partition(vals, len(vals) - want)[len(vals) - want]
            pick = vals >= floor
            ranked = self._shape(cand[pick], vals[pick], limit, None)
            if len(ranked) >= limit:
                return ranked
        return self._shape(cand, vals, limit, None)

    # ---------------------------------------------------------------------------- fuzzy
    def holds_word(self, scope: Mapping[str, Any], word: str) -> bool:
        """Some readable chunk holds ``word`` as a lexeme (``tsv @@ plainto_tsquery('simple',
        word)`` for a word of letters: its lower-cased form)."""
        mask = self.scope_mask(scope)[0]
        h = lexeme_hash(word)
        for seg in self.segments:
            got = seg.postings(word, h)
            if got is not None and mask[got[0]].any():
                return True
        return False

    def fuzzy_terms(self, scope: Mapping[str, Any], terms: Sequence[str], limit: int
                    ) -> list[tuple[str, float]]:
        """``retrievers.fuzzy`` after its word split: only the words no readable row holds as
        typed (a typo or a variant spelling) are matched."""
        if isinstance(terms, str) or not all(isinstance(t, str) and t for t in terms):
            raise IndexInputError("terms are a list of non-empty strings")
        return self.fuzzy(scope, [t for t in terms if not self.holds_word(scope, t)], limit)

    def fuzzy(self, scope: Mapping[str, Any], terms: Sequence[str], limit: int,
              *, pool: int = FUZZY_POOL) -> list[tuple[str, float]]:
        """``retrievers.fuzzy`` over the sealed headers: the readable chunks whose header a term
        matches (``word_similarity >= FUZZY_THRESHOLD``), in table order, the first ``pool`` of
        them scored by the sum of their terms' word similarity, then the SQL shape (DEEP x limit,
        PER_ITEM). ``terms`` are the words no readable row holds as typed."""
        from operating.sealed_search import trigram
        if isinstance(terms, str) or not all(isinstance(t, str) and t for t in terms):
            raise IndexInputError("terms are a list of non-empty strings")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise IndexInputError("limit is a positive integer")
        if not terms:
            return []
        if not all(seg.has_headers for seg in self.segments):
            raise IndexInputError("this index was built without chunk headers")
        from operating.sealed_search import kernel
        mask = self.scope_mask(scope)[0]
        grams = [(t, trigram.trigram_set(t)) for t in terms]
        docs_out: list[np.ndarray] = []
        scores: list[np.ndarray] = []
        taken = 0
        for seg in self.segments:
            n_hdr = seg.n_hdr
            seg_mask = mask[seg.doc_start:seg.doc_start + len(seg.doc_hdr)]
            if not seg_mask.any():
                continue
            # only headers some readable chunk carries are opened and scored
            hdr_ok = np.zeros(n_hdr, dtype=bool)
            hdr_ok[seg.doc_hdr[seg_mask]] = True
            total = np.zeros(n_hdr, dtype=np.float32)
            any_cand = np.zeros(n_hdr, dtype=bool)
            per_term = []
            for _t, tg in grams:
                if not tg:
                    continue
                ids = [k for k in (seg.trigram_id(g) for g in tg) if k >= 0]
                counts = np.zeros(n_hdr, dtype=np.int32)
                for k in ids:
                    counts[seg.trigram_headers(k)] += 1
                # word_similarity <= shared trigrams / the word's trigrams: below half, no match
                cand = np.flatnonzero((counts * 2 >= len(tg)) & hdr_ok)
                if len(cand):
                    per_term.append((tg, cand))
            if not per_term:
                continue
            # the candidates' headers opened and coded in one batch (ASCII vectorised)
            hs = np.unique(np.concatenate([c for _tg, c in per_term]))
            texts = seg.headers(hs)
            seq64, offs, wide = kernel.encode_many([texts[int(h)] for h in hs])
            uniq, inv = np.unique(seq64 >> 2, return_inverse=True)
            seq = ((inv.astype(np.int64) << 2) | (seq64 & 3)).astype(np.int32)
            row_of = {int(h): k for k, h in enumerate(hs)}
            for tg, cand in per_term:
                found = np.zeros(max(len(uniq), 1), dtype=np.uint8)
                codes = [c for c in (kernel.gram_code(g, wide) for g in tg) if c >= 0]
                at = np.searchsorted(uniq, codes)
                ok = (at < len(uniq)) & (uniq[np.minimum(at, len(uniq) - 1)] == codes) \
                    if len(codes) else np.zeros(0, bool)
                found[at[ok]] = 1
                rows = np.array([row_of[int(h)] for h in cand], dtype=np.int64)
                ws = kernel.word_similarity_many(seq, offs, rows, found, len(tg))
                hit = ws.astype(np.float64) >= FUZZY_THRESHOLD   # float4 vs double, as Postgres
                # sum(word_similarity) over the matching words, float4 as Postgres sums real
                total[cand[hit]] += ws[hit]
                any_cand[cand[hit]] = True
            if not any_cand.any():
                continue
            local = np.flatnonzero(seg_mask & any_cand[seg.doc_hdr])
            local = local[:pool - taken]
            docs_out.append(local + seg.doc_start)
            scores.append(total[seg.doc_hdr[local]])
            taken += len(local)
            if taken >= pool:
                break
        if not docs_out:
            return []
        docs_out, scores = np.concatenate(docs_out), np.concatenate(scores)
        if not len(docs_out):
            return []
        return self._shape(docs_out, scores.astype(np.float64), limit, limit * DEEP)

    # ---------------------------------------------------------------------------- bm25, today's rules
    def _readable_postings(self, mask: np.ndarray, lexeme: str
                           ) -> tuple[np.ndarray, np.ndarray]:
        h = lexeme_hash(lexeme)
        docs, tfs = [], []
        for seg in self.segments:
            got = seg.postings(lexeme, h)
            if got is not None:
                keep = mask[got[0]]
                docs.append(got[0][keep])
                tfs.append(got[1][keep])
        if not docs:
            return np.zeros(0, np.int64), np.zeros(0, np.float64)
        return np.concatenate(docs), np.concatenate(tfs)

    def table_df(self, lexeme: str) -> int:
        h = lexeme_hash(lexeme)
        return sum(len(got[0]) for seg in self.segments
                   if (got := seg.postings(lexeme, h)) is not None)

    def common_floor(self) -> float:
        """The table share of the COMMON_ELEMS-th most frequent lexeme: Postgres's column
        statistics keep the lexemes at or above it (``most_common_elems``), and today's BM25
        reads those from the statistics instead of counting them."""
        got = getattr(self, "_floor", None)
        if got is not None:
            return got
        # lexemes with at least 0.2% of some segment's chunks (the floor is about 1%), then
        # their exact table counts summed over every segment
        cands = []
        for seg in self.segments:
            sizes = seg.pd.sizes()
            cands.append(seg.lex_hash[sizes >= max(1, int(0.002 * int(seg.meta["n_docs"])))])
        hs = np.unique(np.concatenate(cands)) if cands else np.zeros(0, np.int64)
        total = np.zeros(len(hs), dtype=np.int64)
        for seg in self.segments:
            lo = np.searchsorted(seg.lex_hash, hs, side="left")
            hi = np.searchsorted(seg.lex_hash, hs, side="right")
            one = hi - lo == 1
            total[one] += (seg.lex_start[lo[one] + 1].astype(np.int64)
                           - seg.lex_start[lo[one]].astype(np.int64))
        top = np.sort(total)[::-1]
        floor = float(top[min(COMMON_ELEMS, len(top)) - 1]) / self.n_docs if len(top) else 1.0
        self._floor = floor
        return floor

    def _bm25_today(self, scope: Mapping[str, Any], lexemes: Sequence[str], limit: int
                    ) -> list[tuple[str, float]]:
        if isinstance(lexemes, str) or not all(isinstance(x, str) and x for x in lexemes):
            raise IndexInputError("lexemes are a list of non-empty strings")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise IndexInputError("limit is a positive integer")
        mask, _readable, n, avgdl = self.scope_mask(scope)
        if not lexemes or n == 0:
            return []
        lexemes = list(dict.fromkeys(lexemes))
        lists = {l: self._readable_postings(mask, l) for l in lexemes}
        floor = self.common_floor()
        total = max(self.n_docs, n)
        df: dict[str, int] = {}
        rare: set[str] = set()
        for l in lexemes:
            share = self.table_df(l) / self.n_docs
            count = len(lists[l][0])
            if share >= floor:          # in the column statistics: never counted, share x n
                df[l] = max(1, int(share * n)) if count else 0
            elif count <= RARE_CAP:
                df[l] = count
                if count:
                    rare.add(l)
            else:                       # more than the cap, rarer than the statistics hold
                df[l] = int(math.sqrt(RARE_CAP * max(floor * total, RARE_CAP)))
        pool = max(BM25_POOL, limit * DEEP)
        present = [l for l in lexemes if df[l]]
        if n >= COMMON_MIN_ROWS:
            heavy = [l for l in present if df[l] > COMMON_SHARE * n]
            if len(heavy) < len(present):
                present = [l for l in present if l not in heavy]
        cand = np.unique(np.concatenate([lists[l][0] for l in rare])) if rare else \
            np.zeros(0, np.int64)
        frequent = [l for l in present if l not in rare]
        if len(cand) < pool and frequent:
            both = lists[frequent[0]][0]
            for l in frequent[1:]:
                both = np.intersect1d(both, lists[l][0], assume_unique=True)
            cand = np.union1d(cand, np.sort(both)[:RARE_CAP])   # table order, as LIMIT reads
        if not len(cand) or not present:
            return []
        scores = np.zeros(len(cand), dtype=np.float64)
        dl = self.doc_len[cand].astype(np.float64)
        for l in present:
            docs, tf = lists[l]
            pos = np.searchsorted(cand, docs)
            hit = (pos < len(cand)) & (cand[np.minimum(pos, len(cand) - 1)] == docs)
            d = df[l]
            idf = np.log(1 + (n - d + 0.5) / (d + 0.5))
            f = tf[hit]
            at = pos[hit]
            scores[at] += idf * f * (BM25_K1 + 1) / (
                f + BM25_K1 * (1 - BM25_B + BM25_B * dl[at] / avgdl))
        keep = scores > 0
        return self._shape(cand[keep], scores[keep], limit, None)
