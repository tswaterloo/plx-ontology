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
ROWS_SQL = f"""
SELECT c.chunk_id, c.audience_key, c.markings, c.kind, {_ITEM} AS item,
       CASE WHEN c.embed_model = %(model)s THEN halfvec_send(c.embedding) END AS emb,
       t.lx, t.tf, c.header
FROM search.chunks c
LEFT JOIN LATERAL (SELECT array_agg(u.lexeme) AS lx,
                          array_agg(coalesce(array_length(u.positions, 1), 1)) AS tf
                   FROM unnest(c.tsv) u) t ON true
WHERE c.ctid >= %(lo)s::tid AND c.ctid < %(hi)s::tid"""


class BuildError(RuntimeError):
    pass


def keyring_for(directory: Path, dev_key_file: Optional[str]) -> KeyRing:
    """The build's key ring: DEK records in ``<dir>/keys.json`` (wrapped only)."""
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
    models = [r[0] for r in conn.execute(
        "SELECT DISTINCT embed_model FROM search.chunks WHERE embed_model IS NOT NULL").fetchall()]
    if len(models) != 1:
        raise BuildError(f"expected one embedding model, found {len(models)}")
    dim = rt.column_dim(conn)
    blocks = conn.execute("SELECT pg_relation_size('search.chunks') / "
                          "current_setting('block_size')::int").fetchone()[0]
    if len(units) > 65535 or len(kinds) > 255:
        raise BuildError("units or kinds past the index's integer widths")
    return {"units": units, "kinds": kinds, "markings": markings, "embed_model": models[0],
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
                "n_vec": int(arrays["codes"].shape[0]), "n_postings": int(len(arrays["post_tf"])),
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
            **packed.prefixed("pd_", packed.encode(lex_start, pdoc[sort])),
            "post_tf": ptf[sort],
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
        for a in range(lo, hi, sub):
            rows = conn.cursor(binary=True).execute(ROWS_SQL, {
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
          cores: Optional[int] = None, low: bool = False,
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
    ap.add_argument("--dsn", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dev-key-file")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--segment-blocks", type=int, default=100_000)
    ap.add_argument("--sub-blocks", type=int, default=2_000)
    ap.add_argument("--max-blocks", type=int)
    ap.add_argument("--cores", type=int, help="at most this many CPUs (implies --low)")
    ap.add_argument("--low", action="store_true", help="nice 19 and idle IO")
    args = ap.parse_args(argv)
    build(args.dsn, Path(args.out), dev_key_file=args.dev_key_file, workers=args.workers,
          segment_blocks=args.segment_blocks, sub_blocks=args.sub_blocks,
          max_blocks=args.max_blocks, cores=args.cores, low=args.low,
          log=lambda m: print(m, flush=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
