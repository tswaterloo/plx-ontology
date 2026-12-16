"""Build a sealed search index from ``search.chunks`` (on a Spark, from a copy of the database):
every array is sealed as it is written, nothing readable reaches the disk.

    PLX_CRYPTO_LOCAL_DEV=1 python3 -m operating.sealed_search.build --dsn '<copy>' \
        --out <dir> --dev-key-file <600 file> --workers 6

Production keys come from AWS KMS (``operating.crypto.kms``); ``--dev-key-file`` is the test
provider and refuses to run without ``PLX_CRYPTO_LOCAL_DEV=1``. The heap is cut into ctid block
ranges (``--segment-blocks``), one segment each, read in short statements (``--sub-blocks``);
each worker seals its own segment, the parent seals the manifest last (an index without its
manifest does not load). The build reads only; it sets ``default_transaction_read_only``.
"""
from __future__ import annotations

import argparse
from array import array
from ontology import parent_watch  # workers end with this process
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import os
import re
from pathlib import Path
import sys
import time
from typing import Any, Callable, Optional

import numpy as np

from operating.crypto.classes import DataClass
from operating.crypto.keys import KeyRing
from operating.sealed_search import index as idx
from operating.sealed_search import packed, trigram
from operating.sealed_search.sealed import DATA_CLASS, SCOPE, DirKeyStore, RecordWriter, Sealer

FORMAT = "plx-sealed-search/v1"
_ITEM = "regexp_replace(c.source_handle, '[#&]page=[0-9]+$', '')"
BLOCK_RANGE = "c.ctid >= %(lo)s::tid AND c.ctid < %(hi)s::tid"


def rows_sql(*, words_only: bool, narrow: bool) -> str:
    """The same projection for a build and a follow, before their respective WHERE clauses."""
    join, header = "", "c.header"
    if words_only:
        embedding, header = "NULL::bytea", "''::text"
    elif narrow:
        # A chunk awaiting its vector must still be in the lexical and fuzzy lists.
        join = ("LEFT JOIN search.chunk_vectors v ON v.kind = c.kind "
                "AND v.content_sha = c.content_sha AND v.embed_model = %(model)s")
        embedding = "halfvec_send(v.embedding)"
    else:
        embedding = "CASE WHEN c.embed_model = %(model)s THEN halfvec_send(c.embedding) END"
    return f"""
SELECT c.chunk_id, c.audience_key, c.markings, c.kind, {_ITEM} AS item,
       {embedding} AS emb, t.lx, t.tf, {header} AS header
FROM search.chunks c
{join}
LEFT JOIN LATERAL (SELECT array_agg(u.lexeme) AS lx,
                          array_agg(coalesce(array_length(u.positions, 1), 1)) AS tf
                   FROM unnest(c.tsv) u) t ON true
"""


class BuildError(RuntimeError):
    pass


def keyring_for(directory: Path, dev_key_file: Optional[str]) -> KeyRing:
    """The build's key ring: DEK records in ``<dir>/keys.json`` (wrapped only). With
    ``PLX_SEALED_SEARCH_KEYS=door`` the record door wraps them (``operating.record_door.
    index_keys``; config ``PLX_RECORD_DOOR_CONFIG``): only the search-index job opens them."""
    if os.environ.get("PLX_SEALED_SEARCH_KEYS", "").strip().lower() == "door":
        from operating.record_door import index_keys, local
        cfg = local.load(Path(os.environ["PLX_RECORD_DOOR_CONFIG"]))
        return index_keys.door_keyring(directory, DataClass.COMMS, DirKeyStore(directory), cfg)
    if os.environ.get("PLX_SEALED_SEARCH_KEYS", "").strip().lower() not in ("", "kms"):
        raise BuildError("PLX_SEALED_SEARCH_KEYS is kms (the default) or door")
    if dev_key_file:
        from operating.crypto.local import LocalDevProvider
        provider: Any = LocalDevProvider(Path(dev_key_file))
        kek = "comms-kek"
    else:
        from operating.crypto import kms
        kek = os.environ.get("PLX_KMS_COMMS_KEY") or ""
        region = os.environ.get("PLX_KMS_REGION") or ""
        if not kek or not region:
            raise BuildError("no KMS key and region for the comms class (PLX_KMS_COMMS_KEY, "
                             "PLX_KMS_REGION) and no dev key file")
        provider = kms.AwsKmsProvider(region)
    return KeyRing(DirKeyStore(directory), provider, {DataClass.COMMS: kek})


def _connect(dsn: str) -> Any:
    import psycopg
    return psycopg.connect(dsn, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=0")


def _yield(conn: Any) -> None:
    """Lower this build's own database backend (same OS user on a build copy) to the lowest
    best-effort IO and CPU priority, so a shared Spark's other work goes first. Where the
    backend belongs to another user this cannot apply; the build says so and goes on."""
    import subprocess
    pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
    for cmd in (["ionice", "-c2", "-n7", "-p", str(pid)], ["renice", "-n", "10", "-p", str(pid)]):
        done = subprocess.run(cmd, capture_output=True, text=True)
        if done.returncode != 0:
            print(f"build: could not lower backend priority ({cmd[0]}): "
                  f"{done.stderr.strip()[:120]}", file=sys.stderr, flush=True)


def catalog(conn: Any) -> dict[str, Any]:
    """Units, markings, kinds, the embedding model and the heap size of ``search.chunks``."""
    from operating.pg import chunk_vectors
    from operating.search import retrievers as rt
    units = rt.audience_keys(conn)
    kinds = [r[0] for r in conn.execute(
        """WITH RECURSIVE k(v) AS (
               (SELECT kind FROM search.chunks ORDER BY kind LIMIT 1)
               UNION ALL SELECT (SELECT kind FROM search.chunks WHERE kind > k.v
                                 ORDER BY kind LIMIT 1) FROM k WHERE k.v IS NOT NULL)
           SELECT v FROM k WHERE v IS NOT NULL""").fetchall()]
    # the markings any row may carry: the table's own CHECK constraint names them (the one
    # definition); a row with any other marking stops the build (``_marks``)
    check = conn.execute(
        """SELECT pg_get_constraintdef(oid) FROM pg_constraint
           WHERE conrelid = 'search.chunks'::regclass AND conname = 'chunks_markings_check'"""
    ).fetchone()
    import re
    markings = sorted(set(re.findall(r"'([a-z_0-9]+)'::text", check[0] if check else "")))
    if not markings or len(markings) > 8:
        raise BuildError("cannot read the markings vocabulary from chunks_markings_check")
    # Resolve the mode inside the exported snapshot. Workers must not consult a
    # process-local mode cache that can straddle a switch or rollback.
    narrow = chunk_vectors.read_mode(conn) == "narrow"
    if narrow:
        config = conn.execute(
            "SELECT model, dim FROM search.embedding_config WHERE singleton").fetchone()
        if not config:
            raise BuildError("missing embedding configuration")
        model, dim = config
    else:
        models = [r[0] for r in conn.execute(
            "SELECT DISTINCT embed_model FROM search.chunks WHERE embed_model IS NOT NULL").fetchall()]
        if len(models) != 1:
            raise BuildError(f"expected one embedding model, found {len(models)}")
        model, dim = models[0], rt.column_dim(conn)
    blocks = conn.execute("SELECT pg_relation_size('search.chunks') / "
                          "current_setting('block_size')::int").fetchone()[0]
    if len(units) > 65535 or len(kinds) > 255:
        raise BuildError("units or kinds past the index's integer widths")
    return {"units": units, "kinds": kinds, "markings": markings, "embed_model": model, "narrow": narrow,
            "dim": int(dim or 0), "blocks": int(blocks)}


HDR_BLOCK = 64


def pack_headers(headers: list[str]) -> tuple[np.ndarray, np.ndarray]:
    """Headers in zlib blocks of HDR_BLOCK: each block = uint32 lengths, then the UTF-8 texts."""
    import struct
    import zlib
    blocks, offs = [], [0]
    for a in range(0, len(headers), HDR_BLOCK):
        texts = [h.encode("utf-8") for h in headers[a:a + HDR_BLOCK]]
        raw = struct.pack(f"<{len(texts)}I", *map(len, texts)) + b"".join(texts)
        z = zlib.compress(raw, 6)
        blocks.append(z)
        offs.append(offs[-1] + len(z))
    if offs[-1] >= 2 ** 32:
        raise BuildError("a segment's compressed headers pass 4 GB")
    return (np.frombuffer(b"".join(blocks), dtype=np.uint8),
            np.array(offs, dtype=np.uint32))


def unpack_header_block(z: bytes, n: int) -> list[str]:
    import struct
    import zlib
    raw = zlib.decompress(z)
    lens = struct.unpack_from(f"<{n}I", raw)
    out, at = [], 4 * n
    for ln in lens:
        out.append(raw[at:at + ln].decode("utf-8"))
        at += ln
    return out


class SegmentWriter:
    """One segment's rows in, sealed arrays out (``finish``). Rows come from the database in
    ``build_segment`` or from a test; every value is checked against the catalog and a row
    outside it stops the build (fail closed: no row is dropped or guessed)."""

    def __init__(self, sealer: Optional[Sealer], directory: Optional[Path], seg: int,
                 cat: dict[str, Any]):
        """``sealer`` None: a delta segment of the search process (``delta``), kept in its
        memory only (``arrays`` and ``vectors``): nothing is written."""
        self.sealer, self.seg, self.cat = sealer, seg, cat
        self.directory = Path(directory) if directory is not None else None
        self.units = {k: i for i, k in enumerate(cat["units"])}
        self.kinds = {k: i for i, k in enumerate(cat["kinds"])}
        self.marks = {m: i for i, m in enumerate(cat["markings"])}
        self.dim = int(cat["dim"])
        if self.dim <= 0 or self.dim % 64:
            raise BuildError("the vector dimension must be a positive multiple of 64")
        self.name = f"s{seg:04d}"
        # the compact postings (variable-byte gaps, nibble frequencies): a words-only build's
        self.compact = bool(cat.get("compact", cat.get("words_only")))
        self.vec_writer = (RecordWriter(sealer, self.directory / f"{self.name}.vec",
                                        f"{self.name}.vec", self.dim * 2)
                           if sealer is not None else None)
        self.vec_rows: list[bytes] = []
        self.ids: list[bytes] = []
        self.d_unit, self.d_marks, self.d_kind = array("H"), array("B"), array("B")
        self.d_item, self.d_len, self.v_doc = array("q"), array("i"), array("i")
        self.codes: list[np.ndarray] = []
        self._pending: list[np.ndarray] = []
        self.lexdict: dict[str, int] = {}
        self.p_lex, self.p_doc, self.p_tf = array("I"), array("I"), array("B")
        # chunk headers (the fuzzy retriever): unique per segment, trigram postings per header
        self.hdr: dict[str, int] = {}
        self.doc_hdr = array("i")
        self.trg: dict[str, array] = {}

    def add(self, chunk_id: str, key: str, markings: Any, kind: str, item: str,
            vector: Optional[np.ndarray], lx: Optional[list], tf: Optional[list],
            header: str = "") -> None:
        doc = len(self.ids)
        if key not in self.units:
            raise BuildError("a chunk's unit is not in the catalog")
        if kind not in self.kinds:
            raise BuildError("a chunk's kind is not in the catalog")
        bits = 0
        for m in markings or ():
            if m not in self.marks:
                raise BuildError("a chunk carries a marking outside the vocabulary")
            bits |= 1 << self.marks[m]
        lx, tf = list(lx or ()), list(tf or ())
        if len(lx) != len(tf) or len(set(lx)) != len(lx):
            raise BuildError("a chunk's lexemes and frequencies do not pair up")
        if tf and (max(tf) > 256 or min(tf) < 1):
            raise BuildError("a term frequency outside 1..256")
        self.ids.append(chunk_id.encode("utf-8"))
        h = self.hdr.get(header)
        if h is None:
            h = self.hdr[header] = len(self.hdr)
            for g in trigram.trigram_set(header):
                got = self.trg.get(g)
                if got is None:
                    got = self.trg[g] = array("I")
                got.append(h)
        self.doc_hdr.append(h)
        self.d_unit.append(self.units[key])
        self.d_marks.append(bits)
        self.d_kind.append(self.kinds[kind])
        self.d_item.append(idx.item_hash(item))
        self.d_len.append(len(lx))
        if lx:
            get = self.lexdict.setdefault
            self.p_lex.extend([get(l, len(self.lexdict)) for l in lx])
            self.p_doc.extend(array("I", [doc]) * len(lx))
            self.p_tf.frombytes(bytes(f - 1 for f in tf))
        if vector is not None:
            vec = np.asarray(vector, dtype="<f2")
            if vec.shape != (self.dim,) or not np.all(np.isfinite(vec)):
                raise BuildError("an embedding of another dimension or not finite")
            if self.vec_writer is not None:
                self.vec_writer.add(vec.tobytes())
            else:
                self.vec_rows.append(vec.tobytes())
            self._pending.append(vec)
            self.v_doc.append(doc)
            if len(self._pending) >= 4096:
                self.codes.append(idx.sign_bits(np.stack(self._pending)))
                self._pending = []

    def vectors(self) -> np.ndarray:
        """A memory segment's full vectors, (n_vec, dim * 2) bytes, in its vector order."""
        if not self.vec_rows:
            return np.zeros((0, self.dim * 2), np.uint8)
        return np.frombuffer(b"".join(self.vec_rows), dtype=np.uint8).reshape(
            len(self.vec_rows), self.dim * 2)

    def finish(self) -> dict[str, Any]:
        arrays = self.arrays()
        n = len(self.ids)
        vec_meta = self.vec_writer.close()
        metas = {k: self.sealer.write_array(self.directory / f"{self.name}.{k}",
                                            f"{self.name}.{k}", v) for k, v in arrays.items()}
        return {"name": self.name, "seg": self.seg, "n_docs": n,
                "n_vec": int(arrays["codes"].shape[0]),
                "n_postings": int(arrays["pv_vstarts"][-1] if "pv_vstarts" in arrays
                                  else len(arrays["post_tf"])),
                "n_lexemes": int(len(arrays["lex_hash"])), "arrays": metas, "vectors": vec_meta}

    def arrays(self) -> dict[str, np.ndarray]:
        """The segment's arrays (what ``finish`` seals; a delta segment keeps them as they
        are)."""
        if self._pending:
            self.codes.append(idx.sign_bits(np.stack(self._pending)))
            self._pending = []
        n = len(self.ids)
        lexemes = list(self.lexdict)
        hashes = np.array([idx.lexeme_hash(l) for l in lexemes], dtype=np.int64)
        order = np.argsort(hashes, kind="stable")
        rank = np.empty(len(order), dtype=np.int64)
        rank[order] = np.arange(len(order))
        plex = (rank[np.frombuffer(self.p_lex, dtype=np.uint32)] if len(self.p_lex)
                else np.zeros(0, np.int64))
        pdoc = np.frombuffer(self.p_doc, dtype=np.uint32).astype(np.int32)
        ptf = np.frombuffer(self.p_tf, dtype=np.uint8)
        sort = np.lexsort((pdoc, plex))
        lex_start = np.zeros(len(lexemes) + 1, dtype=np.int64)
        np.cumsum(np.bincount(plex, minlength=len(lexemes)), out=lex_start[1:])
        blobs = [lexemes[i].encode("utf-8") for i in order]
        lex_offs = np.zeros(len(blobs) + 1, dtype=np.uint32)
        np.cumsum([len(b) for b in blobs], out=lex_offs[1:])
        id_offs = np.zeros(n + 1, dtype=np.int64)
        np.cumsum([len(b) for b in self.ids], out=id_offs[1:])
        grams = list(self.trg)
        g_hash = np.array([idx.lexeme_hash(g) for g in grams], dtype=np.int64)
        g_order = np.argsort(g_hash, kind="stable")
        g_lists = [np.frombuffer(self.trg[grams[i]], dtype=np.uint32) for i in g_order]
        trg_start = np.zeros(len(grams) + 1, dtype=np.int64)
        np.cumsum([len(x) for x in g_lists], out=trg_start[1:])
        g_blobs = [grams[i].encode("utf-8") for i in g_order]
        # header text, zlib blocks of HDR_BLOCK headers (tokenised only for a fuzzy candidate)
        hdr_z, hdr_z_offs = pack_headers(list(self.hdr))
        trg_offs = np.zeros(len(g_blobs) + 1, dtype=np.uint32)
        np.cumsum([len(b) for b in g_blobs], out=trg_offs[1:])
        arrays = {
            "doc_unit": np.frombuffer(self.d_unit, dtype=np.uint16),
            "doc_marks": np.frombuffer(self.d_marks, dtype=np.uint8),
            "doc_kind": np.frombuffer(self.d_kind, dtype=np.uint8),
            "doc_item": np.frombuffer(self.d_item, dtype=np.int64),
            "doc_len": np.frombuffer(self.d_len, dtype=np.int32),
            "id_blob": np.frombuffer(b"".join(self.ids), dtype=np.uint8),
            "id_offs": id_offs,
            "codes": (np.concatenate(self.codes) if self.codes
                      else np.zeros((0, self.dim // 8), np.uint8)),
            "vec_doc": np.frombuffer(self.v_doc, dtype=np.int32),
            "lex_hash": hashes[order],
            "lex_blob": np.frombuffer(b"".join(blobs), dtype=np.uint8),
            "lex_offs": lex_offs,
            **(packed.prefixed("pv_", packed.encode_var(lex_start, pdoc[sort]))
               if self.compact else packed.prefixed("pd_", packed.encode(lex_start, pdoc[sort]))),
            **(packed.encode_tf(ptf[sort]) if self.compact else {"post_tf": ptf[sort]}),
            "doc_hdr": np.frombuffer(self.doc_hdr, dtype=np.int32),
            "trg_hash": g_hash[g_order],
            "trg_blob": np.frombuffer(b"".join(g_blobs), dtype=np.uint8),
            "trg_offs": trg_offs,
            **packed.prefixed("tp_", packed.encode(
                trg_start, np.concatenate(g_lists) if g_lists else np.zeros(0, np.uint32))),
            "hdr_z": hdr_z,
            "hdr_z_offs": hdr_z_offs,
        }
        return arrays


def _snapshot_tx(conn: Any, snapshot_id: str) -> None:
    """Join the build's one exported snapshot (every segment reads the same rows)."""
    if not re.fullmatch(r"[0-9A-F]+-[0-9A-F]+-[0-9]+", snapshot_id):
        raise BuildError(f"not an exported snapshot id: {snapshot_id!r}")
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    conn.execute(f"SET TRANSACTION SNAPSHOT '{snapshot_id}'")


def build_segment(dsn: str, out: str, dev_key_file: Optional[str], index_id: str, seg: int,
                  lo: int, hi: int, sub: int, cat: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    sealer = Sealer(keyring_for(Path(out), dev_key_file), index_id)
    writer = SegmentWriter(sealer, Path(out), seg, cat)
    dim = int(cat["dim"])
    conn = _connect(dsn)
    _yield(conn)
    conn.autocommit = False
    _snapshot_tx(conn, cat["snapshot_id"])
    try:
        sql = rows_sql(words_only=bool(cat.get("words_only")), narrow=bool(cat.get("narrow")))
        for a in range(lo, hi, sub):
            rows = conn.cursor(binary=True).execute(sql + " WHERE " + BLOCK_RANGE, {
                "model": cat["embed_model"], "lo": f"({a},0)",
                "hi": f"({min(a + sub, hi)},0)"}).fetchall()
            for chunk_id, key, markings, kind, item, emb, lx, tf, header in rows:
                vec = None
                if emb is not None:
                    raw = bytes(emb)
                    if int.from_bytes(raw[:2], "big") != dim or len(raw) != 4 + 2 * dim:
                        raise BuildError("an embedding of another dimension")
                    vec = np.frombuffer(raw, dtype=">f2", offset=4).astype("<f2")
                writer.add(chunk_id, key, markings, kind, item, vec, lx, tf, header or "")
    finally:
        conn.rollback()
        conn.close()
    meta = writer.finish()
    meta["blocks"] = [lo, hi]
    meta["seconds"] = round(time.perf_counter() - started, 1)
    return meta


def _ragged_index(starts: np.ndarray, lengths: np.ndarray) -> np.ndarray:
    """Every byte position of rows ``[starts[i], starts[i] + lengths[i])``, row after row."""
    total = int(lengths.sum())
    rows = np.repeat(np.arange(len(starts)), lengths)
    first = np.zeros(len(starts), dtype=np.int64)
    np.cumsum(lengths[:-1], out=first[1:])
    return starts[rows] + (np.arange(total, dtype=np.int64) - first[rows])


def global_lexicon(sealer: Sealer, out: Path, segs: dict[int, dict[str, Any]],
                   batch: int = 1 << 20) -> dict[str, Any]:
    """One lexicon for every segment (a words-only build's): each distinct lexeme's hash and
    text once (8.0M of 24.6M segment entries on the 11.8M-chunk copy), so a loaded segment
    keeps only its sorted hashes. Exact: every segment entry whose hash was seen before is
    checked byte for byte against the first entry with that hash, and two different lexemes
    with one hash stop the build (a segment's hash then names one lexeme only).

    Held at once: the distinct hashes, where each was first seen, and the segments' texts (on
    the box about 1 GB; the plain way, every entry's positions sorted together, sat at 5 GB)."""
    order = sorted(segs)
    g_hash = np.unique(np.concatenate([sealer.read_array(out, segs[i]["arrays"]["lex_hash"], 1)
                                       for i in order]))
    first_seg = np.full(len(g_hash), -1, dtype=np.int32)
    first_loc = np.zeros(len(g_hash), dtype=np.int64)
    blobs: list[np.ndarray] = []
    offs: list[np.ndarray] = []

    def texts(si: int, loc: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        o = offs[si]
        return o[loc].astype(np.int64), (o[loc + 1] - o[loc]).astype(np.int64)

    def same(si: int, loc: np.ndarray, sj: int, ref: np.ndarray) -> None:
        """Entries ``loc`` of segment ``si`` hold the texts of entries ``ref`` of ``sj``."""
        for a in range(0, len(loc), batch):
            p, lp = texts(si, loc[a:a + batch])
            q, lq = texts(sj, ref[a:a + batch])
            if np.any(lp != lq) or not np.array_equal(
                    blobs[si][_ragged_index(p, lp)], blobs[sj][_ragged_index(q, lq)]):
                raise BuildError("two different lexemes share a hash: the index cannot name them")

    for si, i in enumerate(order):
        meta = segs[i]["arrays"]
        h = sealer.read_array(out, meta["lex_hash"], 1)
        blobs.append(sealer.read_array(out, meta["lex_blob"], 1))
        offs.append(sealer.read_array(out, meta["lex_offs"], 1).astype(np.int64))
        idx = np.searchsorted(g_hash, h)
        local = np.arange(len(h), dtype=np.int64)
        # the first entry of each hash not seen before takes it; every other entry is checked
        _u, take = np.unique(idx, return_index=True)
        fresh = np.zeros(len(h), dtype=bool)
        fresh[take] = True
        fresh &= first_seg[idx] < 0
        first_seg[idx[fresh]] = si
        first_loc[idx[fresh]] = local[fresh]
        rest = ~fresh
        if rest.any():
            ridx, rloc = idx[rest], local[rest]
            for sj in np.unique(first_seg[ridx]):
                pick = first_seg[ridx] == sj
                same(si, rloc[pick], int(sj), first_loc[ridx[pick]])
        del h, idx, local, fresh, rest
    lens = np.zeros(len(g_hash), dtype=np.int64)
    for sj in range(len(order)):
        pick = np.flatnonzero(first_seg == sj)
        lens[pick] = texts(sj, first_loc[pick])[1]
    g_offs = np.zeros(len(g_hash) + 1, dtype=np.int64)
    np.cumsum(lens, out=g_offs[1:])
    g_blob = np.empty(int(g_offs[-1]), dtype=np.uint8)
    for sj in range(len(order)):
        pick = np.flatnonzero(first_seg == sj)
        for a in range(0, len(pick), batch):
            part = pick[a:a + batch]
            p, lp = texts(sj, first_loc[part])
            g_blob[_ragged_index(g_offs[part], lp)] = blobs[sj][_ragged_index(p, lp)]
    return {"g_hash": sealer.write_array(out / "lexicon.hash", "lexicon.hash", g_hash),
            "g_blob": sealer.write_array(out / "lexicon.blob", "lexicon.blob", g_blob),
            "g_offs": sealer.write_array(out / "lexicon.offs", "lexicon.offs", g_offs)}


def seal_manifest(keyring: KeyRing, out: Path, index_id: str, cat: dict[str, Any],
                  segs: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Number the segments' rows globally and seal the manifest (last: an index without its
    manifest does not load)."""
    doc_start = vec_start = 0
    segments = []
    for i in sorted(segs):
        seg = segs[i]
        seg["doc_start"], seg["vec_start"] = doc_start, vec_start
        doc_start += seg["n_docs"]
        vec_start += seg["n_vec"]
        segments.append(seg)
    manifest = {"format": FORMAT, "index_id": index_id, "built_at": time.time(),
                "units": cat["units"], "kinds": cat["kinds"], "markings": cat["markings"],
                "embed_model": cat["embed_model"], "dim": cat["dim"], "n_docs": doc_start,
                "lexicon": cat.get("lexicon"),
                # no vectors or headers sealed: only a words-only process may load it
                "words_only": bool(cat.get("words_only")),
                "n_vec": vec_start, "segments": segments,
                # the rows past this index (capture order, design review M5): written by a
                # transaction this snapshot could not see (candidates.recheck_sql's rule)
                "cutoff": cat.get("cutoff")}
    Sealer(keyring, index_id).write_json(out / "manifest.sealed", "manifest", manifest)
    (out / "index.json").write_text(json.dumps({"format": FORMAT, "index_id": index_id}))
    return manifest


def lower_self(cores: Optional[int], log: Callable[[str], None] = print) -> None:
    """Run this build (and the worker processes it starts) behind the host's own work: CPU
    nice 19, idle IO class, and at most ``cores`` CPUs (the highest-numbered ones). For the
    app server, where the keys live (docs/sealed-search.md 6.3)."""
    import subprocess
    os.nice(19 - os.nice(0))
    done = subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], capture_output=True,
                          text=True)
    if done.returncode != 0:
        log(f"build: idle IO class not set: {done.stderr.strip()[:120]}")
    if cores:
        cpus = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(0, set(cpus[-cores:]))
        log(f"build: {min(cores, len(cpus))} of {len(cpus)} CPUs, nice 19, idle IO")


def build(dsn: str, out: Path, *, dev_key_file: Optional[str], workers: int,
          segment_blocks: int, sub_blocks: int, max_blocks: Optional[int] = None,
          cores: Optional[int] = None, low: bool = False, words_only: bool = False,
          compact: Optional[bool] = None,
          log: Callable[[str], None] = print) -> dict[str, Any]:
    if low or cores:
        lower_self(cores, log)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    os.chmod(out, 0o700)
    index_id = os.urandom(8).hex()
    keyring = keyring_for(out, dev_key_file)
    keyring.write_key(DATA_CLASS, SCOPE, index_id)       # the build's one DEK, wrapped
    started = time.perf_counter()
    # one repeatable-read snapshot for the catalog and every segment (exported, held open
    # until the last segment is read): the index is exactly the rows it saw
    hold = _connect(dsn)
    # held idle while the segments read: the server's idle-in-transaction limit would end it
    # (and with it the snapshot later segments join); this session only
    hold.execute("SET idle_in_transaction_session_timeout = 0")
    hold.autocommit = False
    hold.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    snapshot_id, snap = hold.execute(
        "SELECT pg_export_snapshot(), pg_current_snapshot()::text").fetchone()
    cat = catalog(hold)
    cat["snapshot_id"] = snapshot_id
    cat["words_only"] = bool(words_only)
    # the compact form (variable-byte postings, one lexicon): a words-only build's unless asked
    # for the plain one (comparisons)
    cat["compact"] = bool(words_only if compact is None else compact)
    from operating.sealed_search.candidates import cutoff
    cat["cutoff"] = cutoff(snap)
    blocks = cat["blocks"] if max_blocks is None else min(cat["blocks"], max_blocks)
    ranges = [(i, lo, min(lo + segment_blocks, blocks))
              for i, lo in enumerate(range(0, blocks, segment_blocks))]
    log(f"catalog {len(cat['units'])} units {len(cat['kinds'])} kinds, {blocks} blocks, "
        f"{len(ranges)} segments")
    segs: dict[int, dict[str, Any]] = {}
    with ProcessPoolExecutor(max_workers=workers, **parent_watch.pool_init()) as pool:
        jobs = {pool.submit(build_segment, dsn, str(out), dev_key_file, index_id, i, lo, hi,
                            sub_blocks, cat): i for i, lo, hi in ranges}
        for job in as_completed(jobs):
            got = job.result()       # a failed segment fails the build: no partial index
            segs[got["seg"]] = got
            log(f"segment {got['name']}: {got['n_docs']} chunks, {got['n_postings']} postings, "
                f"{got['seconds']} s")
    hold.rollback()
    hold.close()
    if cat["compact"]:   # one lexicon for every segment (the loaded segments keep only hashes)
        cat["lexicon"] = global_lexicon(Sealer(keyring, index_id), out, segs)
    manifest = seal_manifest(keyring, out, index_id, cat, segs)
    summary = {"index_id": index_id, "n_docs": manifest["n_docs"], "n_vec": manifest["n_vec"],
               "postings": sum(s["n_postings"] for s in manifest["segments"]),
               "segments": len(manifest["segments"]),
               "seconds": round(time.perf_counter() - started, 1),
               "bytes_on_disk": sum(p.stat().st_size for p in out.iterdir())}
    log(json.dumps(summary))
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dsn", required=True, help="'default': the API's database (PLX_PG_DSN)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--dev-key-file")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--segment-blocks", type=int, default=100_000)
    ap.add_argument("--sub-blocks", type=int, default=2_000)
    ap.add_argument("--max-blocks", type=int)
    ap.add_argument("--cores", type=int, help="at most this many CPUs (implies --low)")
    ap.add_argument("--low", action="store_true", help="nice 19 and idle IO")
    ap.add_argument("--words-only", action="store_true",
                    help="the word list alone: no embeddings or headers read or sealed")
    ap.add_argument("--plain-postings", action="store_true",
                    help="with --words-only: the plain posting form (for comparisons)")
    args = ap.parse_args(argv)
    if args.dsn == "default":
        from operating.pg import config as pg_config
        args.dsn = pg_config.dsn()
    build(args.dsn, Path(args.out), dev_key_file=args.dev_key_file, workers=args.workers,
          segment_blocks=args.segment_blocks, sub_blocks=args.sub_blocks,
          max_blocks=args.max_blocks, cores=args.cores, low=args.low,
          words_only=args.words_only, compact=False if args.plain_postings else None,
          log=lambda m: print(m, flush=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
