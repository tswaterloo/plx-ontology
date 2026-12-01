"""Option (b) measured: what a keyed random rotation of the embeddings and per-scope blind word
tokens keep (similarity, exact-word match) and what someone holding the database still learns.
Reads a built sealed index (its sealed vector rows and postings); prints aggregates only.

1. Rotation keeps search: cosine before and after an orthogonal rotation Q (stored as halfvec),
   top-10/top-50 of the real questions identical or not.
2. Known pairs: an attacker who knows k chunk texts (a guessed signature or disclaimer confirmed
   against ``content_sha``, a forwarded public newsletter) embeds them with the public model and
   solves orthogonal Procrustes for Q; we report the cosine between the recovered and the true
   raw embeddings of held-out rows (raw embeddings invert to text, Morris et al. 2023).
3. No pairs: an attacker with a similar corpus aligns the two point clouds by their covariance
   eigenvectors (signs by third moments) and refines by Procrustes on mutual nearest neighbours.
4. Blind word tokens: per-scope HMAC tokens show each token's document frequency in a scope; an
   attacker ranks them against word frequencies of a reference corpus (here: every other unit,
   an optimistic stand-in for public text) and reads the token as the same-rank word.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import time

import numpy as np


def keyed_rotation(key: bytes, dim: int) -> np.ndarray:
    """Q = the orthogonal factor of a Gaussian matrix drawn from a key-seeded generator."""
    seed = int.from_bytes(hmac.new(key, b"plx-rotation-v1", hashlib.sha256).digest(), "big")
    g = np.random.Generator(np.random.PCG64(seed)).standard_normal((dim, dim))
    q, r = np.linalg.qr(g)
    return (q * np.sign(np.diag(r))).astype(np.float64)


def procrustes(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """argmin_Q ||Q x - y|| over orthogonal Q (rows are vectors)."""
    u, _s, vt = np.linalg.svd(y.T @ x)
    return u @ vt


def recovered(q_hat: np.ndarray, q: np.ndarray, x: np.ndarray) -> float:
    """Mean cosine between the attacker's raw estimate Q_hat^T (Q x) and the true x."""
    y = x @ q.T
    est = y @ q_hat
    num = np.sum(est * x, axis=1)
    return float(np.mean(num / (np.linalg.norm(est, axis=1) * np.linalg.norm(x, axis=1))))


def sample_vectors(index, n: int, rng: np.random.Generator) -> np.ndarray:
    rows = np.sort(rng.choice(index.codes.shape[0], size=n, replace=False))
    return index.exact_rows(rows).astype(np.float64)


def eigen_align(xa: np.ndarray, yb: np.ndarray, refine: int = 5) -> np.ndarray:
    """Q_hat from two clouds alone: eigenvectors of their covariances paired by rank, signs by
    third moments, then Procrustes on mutual nearest neighbours (a few rounds)."""
    def eig(z):
        zc = z - z.mean(axis=0)
        w, v = np.linalg.eigh(zc.T @ zc / len(z))
        v = v[:, ::-1]
        s = np.sign(np.mean((zc @ v) ** 3, axis=0))
        return v * np.where(s == 0, 1, s)
    va, vb = eig(xa), eig(yb)
    q_hat = vb @ va.T
    for _ in range(refine):
        m = min(len(xa), 8000)
        a, b = xa[:m] @ q_hat.T, yb[:m]
        a /= np.linalg.norm(a, axis=1, keepdims=True)
        bn = b / np.linalg.norm(b, axis=1, keepdims=True)
        sims = a @ bn.T
        ab, ba = sims.argmax(axis=1), sims.argmax(axis=0)
        mutual = np.flatnonzero(ba[ab] == np.arange(m))
        if len(mutual) < 32:
            break
        q_hat = procrustes(xa[:m][mutual], yb[:m][ab[mutual]])
    return q_hat


def token_frequency_attack(index, unit: int) -> dict[str, float]:
    """Per-scope blind tokens of one unit ranked against the rest of the corpus by df."""
    hashes, df_a, df_rest = [], [], []
    for seg in index.segments:
        docs = seg.pd.all()
        if not len(docs):
            continue
        units = index.doc_unit[docs + seg.doc_start]
        in_a = (units == unit).astype(np.int64)
        starts = seg.lex_start[:-1].astype(np.int64)
        counts = np.diff(seg.lex_start.astype(np.int64))
        nz = counts > 0
        a = np.add.reduceat(in_a, starts[nz])
        hashes.append(seg.lex_hash[nz])
        df_a.append(a)
        df_rest.append(counts[nz] - a)
    h = np.concatenate(hashes)
    uniq, inv = np.unique(h, return_inverse=True)
    fa = np.bincount(inv, weights=np.concatenate(df_a))
    fr = np.bincount(inv, weights=np.concatenate(df_rest))
    in_scope = np.flatnonzero(fa > 0)
    order_a = in_scope[np.argsort(-fa[in_scope], kind="stable")]
    order_r = np.argsort(-fr, kind="stable")[:len(order_a)]
    guess_ok = order_a[:len(order_r)] == order_r[:len(order_a)]
    occ = fa[order_a]
    out = {"tokens_in_scope": int(len(order_a)), "postings_in_scope": int(occ.sum())}
    for top in (100, 1000):
        out[f"top{top}_tokens_identified"] = float(guess_ok[:top].mean())
    out["occurrences_identified"] = float((occ[:len(guess_ok)] * guess_ok).sum() / occ.sum())
    # a frequency-rank guess within +-5 ranks (an attacker also tests neighbours with co-occurrence)
    pos_r = {int(v): i for i, v in enumerate(order_r)}
    near = np.array([abs(pos_r.get(int(v), 10 ** 9) - i) <= 5 for i, v in enumerate(order_a[:1000])])
    out["top1000_within_5_ranks"] = float(near.mean())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", required=True)
    ap.add_argument("--dev-key-file", required=True)
    ap.add_argument("--vectors", required=True, help="the real questions' vectors (.npy)")
    ap.add_argument("--sample", type=int, default=200000)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    from operating.sealed_search.build import keyring_for
    from operating.sealed_search.index import SealedIndex
    index = SealedIndex.load(Path(args.index), keyring_for(Path(args.index), args.dev_key_file))
    rng = np.random.default_rng(11)
    res: dict = {}
    q = keyed_rotation(os.urandom(32), index.dim)
    x = sample_vectors(index, args.sample, rng)
    qv = np.load(args.vectors).astype(np.float64)
    # 1. invariance after storing the rotated vectors as halfvec
    y16 = (x @ q.T).astype(np.float16).astype(np.float64)
    qy = qv @ q.T
    def cos(a, b):
        return (a @ b.T) / (np.linalg.norm(a, axis=1)[:, None] * np.linalg.norm(b, axis=1)[None])
    s0, s1 = cos(qv, x.astype(np.float16).astype(np.float64)), cos(qy, y16)
    same10 = same50 = 0
    for i in range(len(qv)):
        a0, a1 = np.argsort(-s0[i])[:50], np.argsort(-s1[i])[:50]
        same10 += set(a0[:10]) == set(a1[:10])
        same50 += set(a0) == set(a1)
    res["rotation"] = {"max_abs_cosine_change": float(np.abs(s0 - s1).max()),
                       "top10_identical": int(same10), "top50_identical": int(same50),
                       "of": len(qv), "sample_rows": int(len(x))}
    # 2. known pairs
    held = x[-20000:]
    res["known_pairs"] = {}
    for k in (16, 64, 256, 1024, 4096):
        pairs = x[:k]
        res["known_pairs"][k] = round(recovered(procrustes(pairs, pairs @ q.T), q, held), 4)
    res["no_rotation_baseline_cos"] = round(recovered(np.eye(index.dim), q, held), 4)
    # 3. no pairs: two disjoint halves (the attacker's own corpus vs the stored rows)
    half = len(x) // 2
    t = time.perf_counter()
    q_hat = eigen_align(x[:half], x[half:] @ q.T)
    res["no_pairs_alignment"] = {"recovered_cos": round(recovered(q_hat, q, held), 4),
                                 "seconds": round(time.perf_counter() - t, 1)}
    # 4. blind word tokens, per-scope frequency
    counts = np.bincount(index.doc_unit, minlength=len(index.manifest["units"]))
    mail = [i for i, k in enumerate(index.manifest["units"]) if k.startswith("mail:")]
    res["blind_tokens"] = {}
    for label, unit in (("largest_mailbox", max(mail, key=lambda i: counts[i])),
                        ("median_mailbox", sorted(mail, key=lambda i: counts[i])[len(mail) // 2])):
        res["blind_tokens"][label] = token_frequency_attack(index, unit)
        res["blind_tokens"][label]["chunks"] = int(counts[unit])
    Path(args.out).write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
