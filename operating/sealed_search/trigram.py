"""pg_trgm's trigrams, ``similarity`` and ``word_similarity`` (non-strict), computed in Python so
a word typo and a name are matched in memory exactly as Postgres matches them today
(``chunks_header_trgm``, ``entities_normalized_trgm``). Port of contrib/pg_trgm/trgm_op.c
(generate_trgm_only, calc_word_similarity, iterate_word_similarity, cnt_sml); every value is
checked against Postgres on real rows (``trigram_probe``), float4 arithmetic as Postgres does it.

Trigrams: the text lower-cased, cut into words of letters and digits, each word padded with two
spaces before and one after, every 3-character window. A trigram is kept here as its 3
characters (Postgres folds a multi-byte trigram to a CRC; equality is the same).
"""
from __future__ import annotations

import re

import numpy as np

LPAD, RPAD = "  ", " "


_WORD = re.compile(r"[^\W_]+")   # str.isalnum() characters (pg_trgm: iswalnum)


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def ordered_trigrams(text: str) -> list[str]:
    """The trigrams of every word in text order (generate_trgm_only)."""
    out = []
    for w in words(text):
        padded = LPAD + w + RPAD
        out.extend(padded[i:i + 3] for i in range(len(padded) - 2))
    return out


def trigram_set(text: str) -> set[str]:
    return set(ordered_trigrams(text))


def _sml(count: int, len1: int, len2: int) -> float:
    return float(np.float32(count) / np.float32(len1 + len2 - count))


def similarity(a: str, b: str) -> float:
    """pg_trgm ``similarity``: shared unique trigrams over the union (cnt_sml, non-strict)."""
    ta, tb = trigram_set(a), trigram_set(b)
    if not ta or not tb:
        return 0.0
    common = len(ta & tb)
    return _sml(common, len(ta), len(tb))


_LEFT, _RIGHT = 1, 2


def _ordered_with_bounds(text: str) -> tuple[list[str], list[int]]:
    """Ordered trigrams and, for each, TRGM_BOUND_LEFT (first trigram of its word) and/or
    TRGM_BOUND_RIGHT (last)."""
    out, bounds = [], []
    for w in words(text):
        padded = LPAD + w + RPAD
        grams = [padded[i:i + 3] for i in range(len(padded) - 2)]
        flags = [0] * len(grams)
        flags[0] |= _LEFT
        flags[-1] |= _RIGHT
        out.extend(grams)
        bounds.extend(flags)
    return out, bounds


def word_similarity(word: str, text: str, strict: bool = False) -> float:
    """pg_trgm ``word_similarity(word, text)`` (``strict``: ``strict_word_similarity``): the
    greatest similarity between the trigrams of ``word`` and a continuous extent of the ordered
    trigrams of ``text`` (strict: an extent of whole words)."""
    t1 = ordered_trigrams(word)
    t2, bounds = _ordered_with_bounds(text)
    if not t1 or not t2:
        return 0.0
    set1 = set(t1)
    ulen1 = len(set1)
    ids: dict[str, int] = {}
    trg2 = [ids.setdefault(g, len(ids)) for g in t2]
    found = [False] * len(ids)
    for g, j in ids.items():
        if g in set1:
            found[j] = True
    lastpos = [-1] * len(ids)
    ulen2 = count = 0
    upper = -1
    lower = 0 if strict else -1
    smlr_max = 0.0
    for i, idx in enumerate(trg2):
        if lower >= 0 or found[idx]:
            if lastpos[idx] < 0:
                ulen2 += 1
                if found[idx]:
                    count += 1
            lastpos[idx] = i
        if (bounds[i] & _RIGHT if strict else found[idx]):
            upper = i
            if lower == -1:
                lower = i
                ulen2 = 1
            smlr_cur = _sml(count, ulen1, ulen2)
            tmp_count, tmp_ulen2, prev_lower = count, ulen2, lower
            for tmp_lower in range(lower, upper + 1):
                if not strict or bounds[tmp_lower] & _LEFT:
                    smlr_tmp = _sml(tmp_count, ulen1, tmp_ulen2)
                    if smlr_tmp > smlr_cur:
                        smlr_cur = smlr_tmp
                        ulen2, lower, count = tmp_ulen2, tmp_lower, tmp_count
                tmp_idx = trg2[tmp_lower]
                if lastpos[tmp_idx] == tmp_lower:
                    tmp_ulen2 -= 1
                    if found[tmp_idx]:
                        tmp_count -= 1
            smlr_max = max(smlr_max, smlr_cur)
            for tmp_lower in range(prev_lower, lower):
                tmp_idx = trg2[tmp_lower]
                if lastpos[tmp_idx] == tmp_lower:
                    lastpos[tmp_idx] = -1
    return smlr_max


def alias_text(alias) -> str:
    """``search.alias_text``: the alias words joined by one space (migration 0003)."""
    return " ".join(a for a in alias if a is not None)
