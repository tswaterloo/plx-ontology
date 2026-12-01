"""Entity names in memory: the matching step of ``query_understanding``'s entity lookup
(``_TERMS_SQL``'s ``m``: per term, every entity whose name or alias words the term matches at
the word-similarity threshold, with its word and strict word similarity; and every entity
holding the term as an alias exactly) answered from a sealed in-memory table instead of the
``search.entities`` trigram indexes. Same values (``trigram`` is pg_trgm's arithmetic), same
reader predicate on every row before anything is returned.

The ranking after ``m`` (duplicates per person, windows per term) is unchanged code that only
reads these rows' numbers and ids.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

import numpy as np

from operating.sealed_search import kernel, packed, trigram
from operating.sealed_search.index import lexeme_hash
from operating.sealed_search.packed import Packed

WORD_THRESHOLD = 0.45   # query_understanding.EntityStore.WORD_THRESHOLD


def _blob(values: Sequence[Optional[str]]) -> tuple[np.ndarray, np.ndarray]:
    raw = [(v or "").encode("utf-8") for v in values]
    offs = np.zeros(len(raw) + 1, dtype=np.int64)
    np.cumsum([len(r) for r in raw], out=offs[1:])
    return np.frombuffer(b"".join(raw), dtype=np.uint8), offs


class EntityIndex:
    """Flat arrays only (sealed and opened like the chunk index): ids, names and aliases as
    UTF-8 blobs, a hashed trigram lexicon, each name's and alias text's trigram ids in text
    order, packed trigram postings, hashed exact aliases."""

    def __init__(self, rows: Iterable[tuple], markings: Sequence[str]):
        """rows: (entity_id, type, normalized, alias[], audience_key, markings[])."""
        marks_of = {m: i for i, m in enumerate(markings)}
        ids, names, aliases = [], [], []
        units: dict[str, int] = {}
        unit_keys: list[str] = []
        unit, marks = [], []
        trg_ids: dict[str, int] = {}
        name_codes, alias_codes = [], []
        ax_hash, ax_row = [], []
        for entity_id, _etype, normalized, alias, key, mk in rows:
            i = len(ids)
            ids.append(entity_id)
            names.append(normalized)
            alias = [a for a in (alias or []) if a is not None]
            aliases.append("\x1f".join(alias))
            if key not in units:
                units[key] = len(unit_keys)
                unit_keys.append(key)
            unit.append(units[key])
            bits = 0
            for m in mk or ():
                if m not in marks_of:
                    raise ValueError("an entity carries a marking outside the vocabulary")
                bits |= 1 << marks_of[m]
            marks.append(bits)
            name_codes.append(kernel.encode(normalized or "", trg_ids, add=True))
            alias_codes.append(kernel.encode(trigram.alias_text(alias), trg_ids, add=True))
            for a_ in set(alias):
                ax_hash.append(lexeme_hash(a_))
                ax_row.append(i)
        grams = list(trg_ids)
        g_hash = np.array([lexeme_hash(g) for g in grams], dtype=np.int64)
        order = np.argsort(g_hash, kind="stable")
        g_blob, g_offs = _blob([grams[k] for k in order])
        ax_hash_a = np.array(ax_hash, dtype=np.int64)
        ax_order = np.argsort(ax_hash_a, kind="stable")
        arrays = {
            "unit": np.array(unit, dtype=np.int32), "marks": np.array(marks, dtype=np.uint8),
            "g_hash": g_hash[order], "g_id": order.astype(np.int32),
            "ax_hash": ax_hash_a[ax_order], "ax_row": np.array(ax_row, np.int32)[ax_order],
        }
        arrays["g_blob"], arrays["g_offs"] = g_blob, g_offs
        arrays["id_blob"], arrays["id_offs"] = _blob(ids)
        arrays["name_blob"], arrays["name_offs"] = _blob(names)
        arrays["name_null"] = np.array([n is None for n in names], dtype=np.uint8)
        arrays["alias_blob"], arrays["alias_offs"] = _blob(aliases)
        for prefix, codes in (("n", name_codes), ("a", alias_codes)):
            seq, offs, enc = self._table(codes, len(trg_ids))
            arrays[f"{prefix}_seq"], arrays[f"{prefix}_seq_offs"] = seq, offs
            arrays.update(packed.prefixed(f"{prefix}p_", enc))
        self._attach(arrays, {"markings": list(markings), "unit_keys": unit_keys})

    @classmethod
    def from_arrays(cls, arrays: Mapping[str, np.ndarray], meta: Mapping[str, Any]
                    ) -> "EntityIndex":
        self = cls.__new__(cls)
        self._attach(arrays, meta)
        return self

    def _attach(self, arrays: Mapping[str, np.ndarray], meta: Mapping[str, Any]) -> None:
        self.arrays, self.meta = dict(arrays), dict(meta)
        a = self.arrays
        self.markings = {m: i for i, m in enumerate(meta["markings"])}
        self.unit_keys = list(meta["unit_keys"])
        self.units = {k: i for i, k in enumerate(self.unit_keys)}
        self.unit, self.marks = a["unit"], a["marks"]
        self.n = len(self.unit)
        self.n_trg = len(a["g_hash"])
        self.name_seq, self.name_offs = a["n_seq"], a["n_seq_offs"]
        self.alias_seq, self.alias_offs = a["a_seq"], a["a_seq_offs"]
        self.name_post = Packed.from_arrays(a, "np_")
        self.alias_post = Packed.from_arrays(a, "ap_")
        self._g_blob, self._id_blob = a["g_blob"].tobytes(), a["id_blob"].tobytes()
        self._name_blob, self._alias_blob = a["name_blob"].tobytes(), a["alias_blob"].tobytes()

    def nbytes(self) -> int:
        return sum(v.nbytes for v in self.arrays.values())

    @staticmethod
    def _table(codes: list[list[int]], n_ids: int):
        offs = np.zeros(len(codes) + 1, dtype=np.int64)
        np.cumsum([len(c) for c in codes], out=offs[1:])
        seq = np.fromiter((c for row in codes for c in row), dtype=np.int32, count=int(offs[-1]))
        ids = (seq >> 2).astype(np.int64)
        owner = np.repeat(np.arange(len(codes), dtype=np.int64), np.diff(offs))
        key = np.unique(ids * (len(codes) + 1) + owner)      # unique (trigram, row), sorted
        tri, row = key // (len(codes) + 1), key % (len(codes) + 1)
        starts = np.searchsorted(tri, np.arange(n_ids + 1))
        return seq, offs, packed.encode(starts, row)

    def _text(self, blob: bytes, offs: np.ndarray, i: int) -> str:
        return blob[offs[i]:offs[i + 1]].decode("utf-8")

    def entity_id(self, i: int) -> str:
        return self._text(self._id_blob, self.arrays["id_offs"], i)

    def name(self, i: int) -> Optional[str]:
        if self.arrays["name_null"][i]:
            return None
        return self._text(self._name_blob, self.arrays["name_offs"], i)

    def _gram_id(self, g: str) -> int:
        h = lexeme_hash(g)
        gh, offs = self.arrays["g_hash"], self.arrays["g_offs"]
        lo, hi = int(np.searchsorted(gh, h)), int(np.searchsorted(gh, h, side="right"))
        for k in range(lo, hi):
            if self._g_blob[offs[k]:offs[k + 1]].decode("utf-8") == g:
                return int(self.arrays["g_id"][k])
        return -1

    def visible(self, allowed: Sequence[str], held: Sequence[str]) -> np.ndarray:
        ok = np.zeros(max(len(self.unit_keys), 1), dtype=bool)
        for k in allowed:
            if k in self.units:
                ok[self.units[k]] = True
        held_bits = 0
        for m in held:
            if m in self.markings:
                held_bits |= 1 << self.markings[m]
        return ok[self.unit] & ((self.marks & np.uint8(~held_bits & 0xFF)) == 0)

    def _arm(self, seq: np.ndarray, offs: np.ndarray, post: Packed, term: str,
             rows_ok: np.ndarray, threshold: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(rows, word similarity, strict word similarity) of the readable rows the term
        matches at the threshold."""
        tg = trigram.trigram_set(term)
        if not tg:
            return (np.zeros(0, np.int64),) + (np.zeros(0, np.float32),) * 2
        ids = [k for k in (self._gram_id(g) for g in tg) if k >= 0]
        counts = np.zeros(self.n, dtype=np.int32)
        for k in ids:
            counts[post.get(k)] += 1
        # word_similarity <= shared trigrams / the term's trigrams
        cand = np.flatnonzero((counts >= threshold * len(tg) - 1e-9) & rows_ok)
        found = np.zeros(max(self.n_trg, 1), dtype=np.uint8)
        found[ids] = 1
        ws = kernel.word_similarity_many(seq, offs, cand, found, len(tg))
        keep = ws.astype(np.float64) >= threshold   # float4 vs the double threshold, as Postgres
        cand, ws = cand[keep], ws[keep]
        sws = kernel.word_similarity_many(seq, offs, cand, found, len(tg), strict=True)
        return cand, ws, sws

    def match(self, terms: Sequence[str], rows_ok: np.ndarray, *, alias_forms: Sequence[str] = (),
              threshold: float = WORD_THRESHOLD) -> list[tuple]:
        """``m``: (term, entity_id, exact, ws, sws, arm) for each match among ``rows_ok``."""
        out = []
        for term in dict.fromkeys(terms):
            rows, ws, sws = self._arm(self.name_seq, self.name_offs, self.name_post, term,
                                      rows_ok, threshold)
            for i, w, s in zip(rows, ws, sws):
                name = self.name(int(i))
                if name is not None:
                    out.append((term, self.entity_id(int(i)), name == term, float(w), float(s),
                                "name"))
            rows, ws, sws = self._arm(self.alias_seq, self.alias_offs, self.alias_post, term,
                                      rows_ok, threshold)
            for i, w, s in zip(rows, ws, sws):
                out.append((term, self.entity_id(int(i)), False, float(w), float(s), "alias"))
        seen = set()
        axh, axr = self.arrays["ax_hash"], self.arrays["ax_row"]
        for form in alias_forms:
            h = lexeme_hash(form)
            for i in axr[int(np.searchsorted(axh, h)):int(np.searchsorted(axh, h, side="right"))]:
                i = int(i)
                if rows_ok[i] and i not in seen and form in self._text(
                        self._alias_blob, self.arrays["alias_offs"], i).split("\x1f"):
                    seen.add(i)
                    out.append(("alias", self.entity_id(i), True, 1.0, 1.0, "exact"))
        return out
