"""The sealed process's second artifact: entity names and ILIKE candidates, built from a copy
and sealed like the chunk index (one comms-class data key per build, every array an AES-GCM
block file, the manifest sealed last), opened in memory at start.

    PLX_CRYPTO_LOCAL_DEV=1 python3 -m operating.sealed_search.aux --out <dir> --dev-key-file <f>
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional

import numpy as np

from operating.sealed_search import cell_words as cell_words_mod
from operating.sealed_search.candidates import CandidateIndex, ColumnIndex, Handles
from operating.sealed_search.entities import EntityIndex
from operating.sealed_search.packed import Packed
from operating.sealed_search.sealed import DATA_CLASS, SCOPE, Sealer

FORMAT = "plx-sealed-aux/v1"
MARKINGS = ["finance", "l5", "pii", "purchasing_prices", "quality_controlled"]


def _seal(sealer: Sealer, out: Path, prefix: str, arrays: dict[str, np.ndarray]) -> dict:
    return {k: sealer.write_array(out / f"{prefix}.{k}", f"{prefix}.{k}", v)
            for k, v in arrays.items()}


def _open(sealer: Sealer, out: Path, metas: dict) -> dict[str, np.ndarray]:
    return {k: sealer.read_array(out, m, 8) for k, m in metas.items()}


def build(dsn: str, out: Path, dev_key_file: Optional[str], log=print,
          cell_words: Optional[Any] = None) -> dict[str, Any]:
    """``cell_words``: the sealed value cells' words (``cell_words.CellWords``, built by a
    session holding the reader key pack: ``build_cell_words``), sealed beside the rest."""
    import psycopg
    from operating.sealed_search.build import keyring_for
    out.mkdir(parents=True, exist_ok=False)
    os.chmod(out, 0o700)
    index_id = os.urandom(8).hex()
    keyring = keyring_for(out, dev_key_file)
    keyring.write_key(DATA_CLASS, SCOPE, index_id)
    sealer = Sealer(keyring, index_id)
    t = time.perf_counter()
    conn = psycopg.connect(dsn, options="-c default_transaction_read_only=on")
    rows = conn.execute("SELECT entity_id, type, normalized, alias, audience_key, markings "
                        "FROM search.entities").fetchall()
    ents = EntityIndex(rows, MARKINGS)
    del rows
    manifest: dict[str, Any] = {"format": FORMAT, "index_id": index_id,
                                "entities": {"meta": ents.meta,
                                             "arrays": _seal(sealer, out, "ent", ents.arrays)}}
    log(f"entities: {ents.n} rows, {ents.nbytes() / 2**20:.0f} MB, {time.perf_counter() - t:.0f} s")
    t = time.perf_counter()
    cands = CandidateIndex.build_from(conn, log=log)
    conn.close()
    tables: dict[int, str] = {}
    cand_meta: dict[str, Any] = {"tables": {}, "columns": {}}
    for name, col in cands.columns.items():
        qual = name.rsplit(".", 1)[0]
        if id(col.handles) not in tables:
            tables[id(col.handles)] = qual
            cand_meta["tables"][qual] = _seal(sealer, out, f"h.{qual}", {
                "blob": np.frombuffer(col.handles.blob, dtype=np.uint8),
                "offs": col.handles.offs})
        p = col.post
        cand_meta["columns"][name] = {
            "table": qual, "watermark": col.watermark,
            "arrays": _seal(sealer, out, f"c.{name}", {
                "gram_hash": col.gram_hash, "gaps": p.gaps, "starts": p.starts, "exc": p.exc,
                "exc_starts": p.exc_starts})}
    manifest["candidates"] = cand_meta
    if cell_words is not None:
        manifest["cell_words"] = {"format": cell_words_mod.FORMAT, "as_of": cell_words.as_of,
                                  "arrays": _seal(sealer, out, "cw", cell_words.arrays())}
        log(f"cell words: {len(cell_words.keys)} cells, {cell_words.nbytes() / 2**20:.0f} MB")
    log(f"candidates: {cands.nbytes() / 2**20:.0f} MB, {time.perf_counter() - t:.0f} s")
    sealer.write_json(out / "manifest.sealed", "manifest", manifest)
    (out / "index.json").write_text(json.dumps({"format": FORMAT, "index_id": index_id}))
    return {"bytes_on_disk": sum(p.stat().st_size for p in out.iterdir())}


def load(directory: Path, keyring: Any) -> tuple[EntityIndex, CandidateIndex]:
    head = json.loads((Path(directory) / "index.json").read_text())
    sealer = Sealer(keyring, head["index_id"])
    manifest = sealer.read_json(Path(directory) / "manifest.sealed", "manifest")
    if manifest.get("index_id") != head["index_id"]:
        raise ValueError("manifest of another artifact")
    ents = EntityIndex.from_arrays(_open(sealer, directory, manifest["entities"]["arrays"]),
                                   manifest["entities"]["meta"])
    handles = {}
    for qual, metas in manifest["candidates"]["tables"].items():
        a = _open(sealer, directory, metas)
        h = Handles([])
        h.blob, h.offs = a["blob"].tobytes(), a["offs"]
        handles[qual] = h
    cols = {}
    for name, c in manifest["candidates"]["columns"].items():
        a = _open(sealer, directory, c["arrays"])
        cols[name] = ColumnIndex(name, handles[c["table"]], a["gram_hash"],
                                 Packed(a["gaps"], a["starts"], a["exc"], a["exc_starts"]),
                                 c["watermark"])
    return ents, CandidateIndex(cols)


def load_cell_words(directory: Path, keyring: Any) -> Optional[Any]:
    """The sealed value cells' words of an artifact, or None when it holds none."""
    head = json.loads((Path(directory) / "index.json").read_text())
    sealer = Sealer(keyring, head["index_id"])
    manifest = sealer.read_json(Path(directory) / "manifest.sealed", "manifest")
    part = manifest.get("cell_words")
    if part is None:
        return None
    if part.get("format") != cell_words_mod.FORMAT:
        raise ValueError(f"cell words of another format: {part.get('format')!r}")
    return cell_words_mod.CellWords.from_arrays(_open(sealer, directory, part["arrays"]),
                                                part["as_of"])


def build_cell_words(dsn: str, pack: bytes) -> Any:
    """The sealed value cells' words, read by a session holding ``pack`` (a reader key pack
    of every scope: ``comms_keys.runtime().reader_pack()``), sent only as a bind parameter."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SELECT plx_crypto_set_keys(%s)", (pack,))
        return cell_words_mod.CellWords.build_from(conn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--dev-key-file")
    ap.add_argument("--cell-words", action="store_true",
                    help="also the sealed value cells' words (needs every scope's reader keys)")
    args = ap.parse_args(argv)
    words = None
    if args.cell_words:
        from operating.crypto import comms_keys
        words = build_cell_words(os.environ["DSN"], comms_keys.runtime().reader_pack())
    print(json.dumps(build(os.environ["DSN"], Path(args.out), args.dev_key_file,
                           log=lambda m: print(m, flush=True), cell_words=words)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
