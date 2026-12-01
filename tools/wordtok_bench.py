#!/usr/bin/env python3
"""Word search over sealed values, two designs measured against today on a real slice.

(A) keyed tokens in Postgres: each sealed value's words (``ontology.sq_words``, the index's own
    function) as HMAC tokens under a per-scope key of the search class (``blind_index``'s HKDF),
    in a side table with a GIN index; a query term becomes one token per scope the reader may
    read. Prefix terms (``'abc':*``, what ``plx.find`` writes for every word without a digit)
    get a token of every prefix, so the token match is exact (the most favourable A: no
    recheck). Labels: a token per normalised 3-gram (``candidates.norm``), candidates opened
    and rechecked with ILIKE in Postgres.
(B) the sealed search process's in-memory index: the same words and 3-grams held in a separate
    process's memory (no token, no word list in the database), asked over a Unix socket with
    the search process's own framing; the plain cells still read the GIN index.

Both against today (plaintext GIN / trigram indexes) on the same rows, every result compared as
a set. Prints only counts and timings, never a value. Run on a Spark at nice 10 against a slice
copied into a test database (never the box, never a live database)::

    PLX_CRYPTO_LOCAL_DEV=1 python3 tools/wordtok_bench.py prepare --dsn ... --work DIR
    PLX_CRYPTO_LOCAL_DEV=1 python3 tools/wordtok_bench.py bench --dsn ... --work DIR \
        --questions-dsn ... --scopes-total 6848 --record-scopes-total 9769

``--questions-dsn``: where ``search.query_log`` is read (60 distinct real questions since
11-10 in md5 order, the sealed-search bench's rule); their words are the terms.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Any, Iterable, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SQ_WORDS = (ROOT / "operating/pg/migrations/0010_ontology_words.sql").read_text()
SQ_WORDS = SQ_WORDS[SQ_WORDS.index("CREATE FUNCTION ontology.sq_words"):]
SQ_WORDS = SQ_WORDS[:SQ_WORDS.index("$$;") + 3]
ORDER_VIEW = ("CREATE OR REPLACE VIEW ontology.value_field_order AS SELECT f.field, (row_number() "
              "OVER (ORDER BY f.property COLLATE \"C\", f.field_path COLLATE \"C\", f.field))::bigint "
              "AS ord FROM ontology.value_fields f")
SCOPE_FN = ("CREATE SCHEMA IF NOT EXISTS crypto; CREATE OR REPLACE FUNCTION crypto.comms_scope(text) "
            "RETURNS text LANGUAGE sql IMMUTABLE AS $$ SELECT 'c' || left(md5($1), 24) $$")
CONTENT = ("mail", "teams", "sharepoint", "meetings", "planner")
SELECTION = (f"(system IN ({', '.join(repr(s) for s in CONTENT)}) "
             "OR type IN ('Person', 'Contact'))")
WORD_SQL = ("SELECT c.src, c.field, c.kind FROM {t} c WHERE ontology.sq_words(c.value) @@ %s::tsquery "
            "AND c.value_num IS NULL AND c.value IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM ontology.packed_sources p WHERE p.src = c.src)")
TOKEN_SQL = ("SELECT t.src, t.field, t.kind FROM ontology.value_word_tokens t WHERE t.toks @@ %s::tsquery "
             "AND NOT EXISTS (SELECT 1 FROM ontology.packed_sources p WHERE p.src = t.src)")
TOKEN_BYTES = 12
PLAIN, SEALED = "ontology.value_cells_p", "ontology.value_cells"   # after ``prepare``
# the bench's own tables, only ever in its throwaway slice database (never a served one)
CELLS_S, TOKENS = "ontology.value_cells_s", "ontology.value_word_tokens"
RECORDS_S, LABEL_TOKENS = "biz.records_s", "biz.record_label_tokens"
OPENED = "convert_from(plx_open(r.label_enc, 'biz.records', 'label_enc', r.rid::text), 'UTF8')"


def log(*a: Any) -> None:
    print(*a, file=sys.stderr, flush=True)


def connect(dsn: str):
    import psycopg
    return psycopg.connect(dsn, autocommit=True)


def keyring(work: Path):
    from operating.crypto.classes import DataClass
    from operating.crypto.keys import KeyRing, MemoryKeyStore
    from operating.crypto.local import LocalDevProvider
    path = work / "keks.json"
    if not path.exists():
        LocalDevProvider.create_key_file(path, ["dev-comms", "dev-identity", "dev-search"])
    store_path = work / "keys.json"
    store = MemoryKeyStore()
    ring = KeyRing(store, LocalDevProvider(path), {DataClass.COMMS: "dev-comms",
                                                   DataClass.IDENTITY: "dev-identity",
                                                   DataClass.SEARCH: "dev-search"})
    return ring, store_path


def label_scope(access_class: Any) -> str:
    """A label's key scope in the bench: its access class as an opaque 25-byte scope id (the
    key pack's fixed scope width, as crypto.comms_scope makes them)."""
    return "c" + hashlib.md5(f"ac{access_class}".encode()).hexdigest()[:24]


# ----------------------------------------------------------------------------- tokens (A)
class Tokens:
    """Per-scope HMAC keys from the search root (blind_index's HKDF, one key per scope and
    use), tokens 12 bytes as hex."""

    def __init__(self, root: bytes, use: str):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from operating.crypto.blind_index import _SALT, _info
        from operating.crypto.classes import DataClass
        self._derive = lambda scope: HKDF(hashes.SHA256(), 32, _SALT, _info(
            DataClass.SEARCH, scope, use)).derive(root)
        self._keys: dict[str, Any] = {}

    def mac(self, scope: str) -> Any:
        m = self._keys.get(scope)
        if m is None:
            m = self._keys[scope] = hmac.new(self._derive(scope), digestmod=hashlib.sha256)
        return m

    def token(self, scope: str, tag: bytes, text: str) -> str:
        m = self.mac(scope).copy()
        m.update(tag + text.encode("utf-8"))
        return m.digest()[:TOKEN_BYTES].hex()


def word_tokens(tok: Tokens, scope: str, words: Iterable[str]) -> set[str]:
    out = set()
    for w in words:
        out.add(tok.token(scope, b"w\0", w))
        for k in range(1, len(w) + 1):
            out.add(tok.token(scope, b"p\0", w[:k]))
    return out


def gram_tokens(tok: Tokens, scope: str, label: str) -> set[str]:
    from operating.sealed_search.candidates import grams, norm
    return {tok.token(scope, b"g\0", g) for g in grams(norm(label))}


def tsq(tokens: Iterable[str]) -> str:
    return "(" + " | ".join(f"'{t}'" for t in tokens) + ")"


def token_query(tok: Tokens, scopes: Sequence[str], tree: Any) -> str:
    """The tsquery over tokens of a parsed tsquery (ontology_reader._parse_tsquery tree)."""
    if tree[0] == "term":
        tag = b"p\0" if tree[2] else b"w\0"
        return tsq(tok.token(s, tag, tree[1]) for s in scopes)
    if tree[0] == "!":
        return "!" + token_query(tok, scopes, tree[1])
    return ("(" + token_query(tok, scopes, tree[1]) + f" {tree[0]} "
            + token_query(tok, scopes, tree[2]) + ")")


# ----------------------------------------------------------------------------- prepare
def bucket(scope: str, buckets: int) -> str:
    """The token key's scope: the value's own scope, or (``buckets`` > 0) one of ``buckets``
    groups of scopes (fewer tokens a query, more values sharing a key)."""
    if not buckets:
        return scope
    return f"b{int(hashlib.sha256(scope.encode()).hexdigest()[:8], 16) % buckets}"


def prepare(dsn: str, work: Path, with_tokens: bool = True, buckets: int = 0,
            tokens_only: bool = False, cells_only: bool = False) -> None:
    """``cells_only``: the value cells alone (no biz.records labels: tools/cells_delta_bench)."""
    from operating.crypto import cells
    from operating.crypto.classes import DataClass
    from operating.crypto.envelope import Envelope, Field
    from operating.crypto.convert import row_key
    work.mkdir(parents=True, exist_ok=True)
    ring, _ = keyring(work)
    env = Envelope(ring)
    conn = connect(dsn)
    conn.execute("SET maintenance_work_mem = '2GB'")
    conn.execute(SQ_WORDS.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"))
    conn.execute(ORDER_VIEW)
    conn.execute(SCOPE_FN)
    if tokens_only:
        return prepare_tokens(conn, work, buckets)
    t = time.perf_counter()
    conn.execute("CREATE INDEX IF NOT EXISTS value_cells_words ON ontology.value_cells USING gin "
                 "(ontology.sq_words(value)) WHERE value_num IS NULL AND value IS NOT NULL")
    if not cells_only:
        conn.execute("CREATE INDEX IF NOT EXISTS records_label_trgm ON biz.records USING gin "
                     "(label gin_trgm_ops)")
        conn.execute("CREATE INDEX IF NOT EXISTS records_type_label ON biz.records (type, label "
                     "text_pattern_ops)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS records_rid ON biz.records (rid)")
    log(f"plain indexes {time.perf_counter() - t:.0f} s")
    ids = {}
    for p, f, _k in cells.declared():
        row = conn.execute("SELECT field FROM ontology.value_fields WHERE property = %s AND "
                           "field_path = %s", (p, f)).fetchone()
        if row:
            ids[int(row[0])] = p
    log(f"declared fields here: {len(ids)}")
    # the sealed copy of value_cells: declared cells' value -> value_enc
    conn.execute("DROP TABLE IF EXISTS ontology.value_cells_s CASCADE")
    conn.execute(f"CREATE TABLE {CELLS_S} AS SELECT c.*, NULL::bytea AS value_enc "
                 "FROM ontology.value_cells c")
    conn.execute("ALTER TABLE ontology.value_cells_s ADD PRIMARY KEY (src, field)")
    rows = conn.execute(
        "SELECT c.src, c.field, c.kind, c.value, crypto.comms_scope(o.audience_key), "
        "coalesce(to_char(o.first_recorded_at::timestamptz AT TIME ZONE 'UTC', 'YYYY-MM'), '2026-12'), "
        "tsvector_to_array(ontology.sq_words(c.value)), o.audience_key "
        "FROM ontology.value_cells c JOIN ontology.value_sources s ON s.src = c.src "
        "JOIN ontology.object_versions v ON v.ver = s.ver JOIN ontology.objects o ON "
        "o.object_id = v.object_id WHERE c.field = ANY(%s) AND c.value IS NOT NULL",
        (sorted(ids),)).fetchall()
    log(f"sealing {len(rows)} cells")
    sealed = []
    tok = Tokens(ring.index_root(), "value-word") if with_tokens else None
    toks = []
    for src, field, kind, value, scope, period, words, _aud in rows:
        blob = env.seal(Field(DataClass.COMMS, cells.TABLE, cells.TARGET, scope),
                        row_key([src, field]), value, period)
        sealed.append((src, field, blob))
        if tok is not None and words is not None:
            # the words of the value exactly as the index cuts them (sq_words in Postgres),
            # only for the cells the plain index would hold (value_num NULL: all declared)
            toks.append((src, field, kind, " ".join(f"'{t}'" for t in sorted(
                word_tokens(tok, bucket(scope, buckets), words)))))
    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE s (src bigint, field int, blob bytea)")
        with cur.copy("COPY s FROM STDIN") as cp:
            for r in sealed:
                cp.write_row(r)
        cur.execute("UPDATE ontology.value_cells_s c SET value = NULL, value_enc = s.blob FROM s "
                    "WHERE c.src = s.src AND c.field = s.field")
        log(f"sealed {cur.rowcount}")
    conn.execute("CREATE INDEX value_cells_s_words ON ontology.value_cells_s USING gin "
                 "(ontology.sq_words(value)) WHERE value_num IS NULL AND value IS NOT NULL")
    if with_tokens:
        conn.execute("DROP TABLE IF EXISTS ontology.value_word_tokens")
        conn.execute(f"CREATE TABLE {TOKENS} (src bigint, field int, kind int, "
                     "toks tsvector, PRIMARY KEY (src, field))")
        with conn.cursor() as cur, cur.copy("COPY ontology.value_word_tokens FROM STDIN") as cp:
            for r in toks:
                cp.write_row(r)
        t = time.perf_counter()
        conn.execute("CREATE INDEX value_word_tokens_gin ON ontology.value_word_tokens USING gin (toks)")
        log(f"token index {time.perf_counter() - t:.0f} s")
    if not cells_only:
        # biz.records: the selection's label sealed (scope: its access class)
        conn.execute("DROP TABLE IF EXISTS biz.records_s CASCADE")
        conn.execute(f"CREATE TABLE {RECORDS_S} AS SELECT r.*, NULL::bytea AS label_enc "
                     "FROM biz.records r")
        rows = conn.execute(f"SELECT rid, label, access_class FROM biz.records WHERE {SELECTION} "
                            "AND label IS NOT NULL").fetchall()
        log(f"sealing {len(rows)} labels")
        gtok = Tokens(ring.index_root(), "label-gram") if with_tokens else None
        sealed, grams = [], []
        for rid, label, ac in rows:
            scope = label_scope(ac)
            sealed.append((rid, env.seal(Field(DataClass.COMMS, "biz.records", "label_enc", scope),
                                         str(rid), label, "2026-12")))
            if gtok is not None:
                grams.append((rid, " ".join(f"'{t}'" for t in sorted(
                    gram_tokens(gtok, bucket(scope, buckets), label)))))
        with conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE l (rid bigint, blob bytea)")
            with cur.copy("COPY l FROM STDIN") as cp:
                for r in sealed:
                    cp.write_row(r)
            cur.execute("UPDATE biz.records_s r SET label = NULL, label_enc = l.blob FROM l WHERE r.rid = l.rid")
            log(f"labels sealed {cur.rowcount}")
        conn.execute("CREATE UNIQUE INDEX records_s_rid ON biz.records_s (rid)")
        conn.execute("CREATE INDEX records_s_label_trgm ON biz.records_s USING gin (label gin_trgm_ops)")
        conn.execute("CREATE INDEX records_s_type_label ON biz.records_s (type, label text_pattern_ops)")
        if with_tokens:
            conn.execute("DROP TABLE IF EXISTS biz.record_label_tokens")
            conn.execute(f"CREATE TABLE {LABEL_TOKENS} (rid bigint PRIMARY KEY, toks tsvector)")
            with conn.cursor() as cur, cur.copy("COPY biz.record_label_tokens FROM STDIN") as cp:
                for r in grams:
                    cp.write_row(r)
            conn.execute("CREATE INDEX record_label_tokens_gin ON biz.record_label_tokens USING gin (toks)")
    conn.execute("ALTER TABLE ontology.value_cells RENAME TO value_cells_p")
    conn.execute("ALTER TABLE ontology.value_cells_s RENAME TO value_cells")
    conn.execute("VACUUM ANALYZE")
    # the keyring's records (rehearsal keys only) for the bench's session key pack
    recs = list(ring.store.records(DataClass.COMMS))
    keys = ring.read_keys([r.dek_id for r in recs])
    (work / "pack.bin").write_bytes(b"".join(r.dek_id + keys[r.dek_id]._raw + r.scope.encode()
                                             for r in recs))
    (work / "index_root.bin").write_bytes(ring.index_root())
    sizes = conn.execute(
        "SELECT relname, pg_total_relation_size(oid) FROM pg_class WHERE relname IN "
        "('value_cells_words', 'value_cells_s_words', 'value_word_tokens', 'value_word_tokens_gin', "
        "'records_label_trgm', 'records_s_label_trgm', 'record_label_tokens', "
        "'record_label_tokens_gin')").fetchall()
    log(json.dumps({k: round(v / 2 ** 20, 1) for k, v in sizes}))


def prepare_tokens(conn: Any, work: Path, buckets: int) -> None:
    """Only A's two token tables again (another key grouping), from the plain copies."""
    ring, _ = keyring(work)
    root = (work / "index_root.bin").read_bytes()
    tok, gtok = Tokens(root, "value-word"), Tokens(root, "label-gram")
    rows = conn.execute(
        "SELECT c.src, c.field, c.kind, crypto.comms_scope(o.audience_key), "
        "tsvector_to_array(ontology.sq_words(p.value)) FROM ontology.value_cells c "
        "JOIN ontology.value_cells_p p USING (src, field) JOIN ontology.value_sources s ON "
        "s.src = c.src JOIN ontology.object_versions v ON v.ver = s.ver JOIN ontology.objects o "
        "ON o.object_id = v.object_id WHERE c.value_enc IS NOT NULL").fetchall()
    conn.execute("TRUNCATE ontology.value_word_tokens")
    with conn.cursor() as cur, cur.copy("COPY ontology.value_word_tokens FROM STDIN") as cp:
        for src, field, kind, scope, words in rows:
            cp.write_row((src, field, kind, " ".join(f"'{t}'" for t in sorted(
                word_tokens(tok, bucket(scope, buckets), words or ())))))
    rows = conn.execute("SELECT r.rid, p.label, r.access_class FROM biz.records_s r JOIN "
                        "biz.records p USING (rid) WHERE r.label_enc IS NOT NULL").fetchall()
    conn.execute("TRUNCATE biz.record_label_tokens")
    with conn.cursor() as cur, cur.copy("COPY biz.record_label_tokens FROM STDIN") as cp:
        for rid, label, ac in rows:
            cp.write_row((rid, " ".join(f"'{t}'" for t in sorted(
                gram_tokens(gtok, bucket(label_scope(ac), buckets), label)))))
    conn.execute("VACUUM ANALYZE ontology.value_word_tokens")
    conn.execute("VACUUM ANALYZE biz.record_label_tokens")
    (work / "buckets.txt").write_text(str(buckets))
    log(f"token tables rebuilt, buckets={buckets}")


# ----------------------------------------------------------------------------- B: memory
class Memory:
    """What the sealed search process holds for these columns: the sealed cells' words
    (``cell_words.CellWords``, built as production builds it: a session holding the reader
    key pack, the opened values cut by ``sq_words``) and the sealed labels' 3-grams
    (``candidates.ColumnIndex``, bench only)."""

    def __init__(self, dsn: str, pack: bytes):
        from operating.sealed_search.aux import build_cell_words
        from operating.sealed_search.candidates import ColumnIndex
        self.cell_words = build_cell_words(dsn, pack)
        conn = connect(dsn)
        conn.execute("SELECT plx_crypto_set_keys(%s)", (pack,))
        rows = conn.execute(f"SELECT r.rid::text, {OPENED} FROM biz.records_s r "
                            "WHERE r.label_enc IS NOT NULL").fetchall()
        self.labels = ColumnIndex.build("biz.records.label", rows, {"bench": True})
        conn.close()

    def answer(self, req: dict) -> dict:
        from operating.sealed_search.server import answer
        if req["op"] == "value_words":
            return answer(self, req, {})
        got = self.labels.candidates(req["pattern"])
        return {"ok": True, **{k: v for k, v in got.items() if k in ("status", "handles")}}


def serve(dsn: str, path: str, pack: Path) -> None:
    from operating.sealed_search.server import _read_frame, send_frame
    mem = Memory(dsn, pack.read_bytes())
    if os.path.exists(path):
        os.unlink(path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    s.listen(16)
    print("READY", flush=True)
    while True:
        c, _ = s.accept()
        with c:
            send_frame(c, mem.answer(json.loads(_read_frame(c))))


def ask(path: str, req: dict) -> dict:
    from operating.sealed_search.server import _read_frame, send_frame
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(path)
        send_frame(s, req)
        return json.loads(_read_frame(s))


# ----------------------------------------------------------------------------- bench
def questions(dsn: str, n: int = 60) -> list[str]:
    conn = connect(dsn)
    rows = conn.execute(
        "SELECT q FROM (SELECT DISTINCT question AS q FROM search.query_log WHERE at >= "
        "'2026-11-10' AND question IS NOT NULL AND length(question) > 0) x ORDER BY md5(q) LIMIT %s",
        (n,)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def pct(v: Sequence[float], q: float) -> float:
    s = sorted(v)
    return round(s[min(len(s) - 1, int(round(q / 100 * (len(s) - 1))))], 3)


def bench(dsn: str, work: Path, qdsn: str, scopes_total: int, record_scopes_total: int,
          rounds: int, arms_wanted: Sequence[str] = ("today", "A", "B")) -> dict:
    from operating.pg.ontology_reader import _parse_tsquery
    from operating.pg.words import tsquery
    from operating.pg.records_search import _like, indexed, terms
    qs = questions(qdsn)
    word_terms, label_words = [], []
    for q in qs:
        try:
            ws = terms(q)
        except Exception:
            continue
        for w in ws:
            lw = w.lower()
            fts = '"' + lw + '"' + ("" if any(c.isdigit() for c in lw) else "*")
            try:
                word_terms.append(tsquery(fts))
            except Exception:
                pass
        label_words += [ws[i] for i in indexed(ws)]
    word_terms = sorted(set(word_terms))
    label_words = sorted(set(w.lower() for w in label_words))
    log(f"{len(qs)} questions, {len(word_terms)} word terms, {len(label_words)} label words")
    root = (work / "index_root.bin").read_bytes()
    tok, gtok = Tokens(root, "value-word"), Tokens(root, "label-gram")
    conn = connect(dsn)
    present = [r[0] for r in conn.execute(
        "SELECT DISTINCT crypto.comms_scope(o.audience_key) FROM ontology.objects o")]
    scopes = present + [f"pad{i}" for i in range(max(0, scopes_total - len(present)))]
    rpresent = [label_scope(r[0]) for r in conn.execute(
        f"SELECT DISTINCT access_class FROM biz.records WHERE {SELECTION}")]
    rscopes = rpresent + [f"pad{i}" for i in range(max(0, record_scopes_total - len(rpresent)))]
    buckets = int((work / "buckets.txt").read_text()) if (work / "buckets.txt").exists() else 0
    if buckets:
        scopes = rscopes = [f"b{i}" for i in range(buckets)]
    log(f"token key groups: {buckets or 'one per scope'}")
    log(f"scopes: cells {len(present)} here, query carries {len(scopes)}; "
        f"labels {len(rpresent)} here, query carries {len(rscopes)}")
    conn.execute("SELECT plx_crypto_set_keys(%s)", ((work / "pack.bin").read_bytes(),))
    sock = str(work / "mem.sock")
    srv = subprocess.Popen([sys.executable, __file__, "serve", "--dsn", dsn, "--sock", sock,
                            "--pack", str(work / "pack.bin")], stdout=subprocess.PIPE, text=True)
    assert srv.stdout.readline().strip() == "READY"
    from operating.sealed_search import cell_words
    from operating.sealed_search.client import SocketClient
    client = SocketClient([sock])
    out: dict[str, Any] = {"buckets": buckets, "questions": len(qs),
                           "word_terms": len(word_terms),
                           "label_words": len(label_words), "scopes": len(scopes),
                           "record_scopes": len(rscopes)}

    def rows(sql: str, params: Sequence[Any]) -> set:
        return {tuple(r) for r in conn.execute(sql, params)}

    def today_w(q):
        return rows(WORD_SQL.format(t=PLAIN), (q,))

    def a_w(q):
        tq = token_query(tok, scopes, _parse_tsquery(q))
        return rows(WORD_SQL.format(t=SEALED) + " UNION ALL " + TOKEN_SQL, (q, tq))

    def b_w(q):
        # as WordWindows._read reads it: one statement, the plain cells' GIN match and the
        # sealed cells of the process's answer (cell_words.rows_part)
        part, more, known = cell_words.rows_part(q, cell_words.decode(client.value_words(q)))
        return rows(WORD_SQL.format(t=SEALED) + " UNION ALL " + part, (q, *more)) | set(known)

    lab_plain = "SELECT rid FROM {t} WHERE label ILIKE %s ESCAPE '\\'"
    opened = OPENED

    def today_l(p):
        return rows(lab_plain.format(t="biz.records"), (p,))

    def a_l(p):
        from operating.sealed_search.candidates import grams, literal_runs, norm
        runs = [g for run in literal_runs(p) for g in grams(norm(run))]
        if not runs:
            raise ValueError("no 3-gram")
        tq = " & ".join(tsq(gtok.token(s, b"g\0", g) for s in rscopes) for g in sorted(set(runs)))
        return rows(lab_plain.format(t="biz.records_s") + " UNION ALL SELECT r.rid FROM "
                    "biz.record_label_tokens t JOIN biz.records_s r ON r.rid = t.rid WHERE "
                    f"t.toks @@ %s::tsquery AND {opened} ILIKE %s ESCAPE '\\'", (p, tq, p))

    def b_l(p):
        ans = client.candidates("biz.records", "label", p)
        if ans["status"] == "none":
            return rows(lab_plain.format(t="biz.records_s"), (p,))
        if ans["status"] == "all":
            return rows(lab_plain.format(t="biz.records_s") + " UNION ALL SELECT r.rid FROM "
                        f"biz.records_s r WHERE r.label_enc IS NOT NULL AND {opened} ILIKE %s "
                        "ESCAPE '\\'", (p, p))
        return rows(lab_plain.format(t="biz.records_s") + " UNION ALL SELECT r.rid FROM "
                    "biz.records_s r WHERE r.rid = ANY(%s::bigint[]) AND "
                    f"{opened} ILIKE %s ESCAPE '\\'", (p, [int(h) for h in ans["handles"]], p))

    try:
        for name, items, arms in (
                ("value_words", word_terms, {"today": today_w, "A": a_w, "B": b_w,
                                             "today_again": today_w}),
                ("labels", [_like(w) for w in label_words], {"today": today_l, "A": a_l,
                                                              "B": b_l, "today_again": today_l})):
            arms = {a: f for a, f in arms.items() if a in arms_wanted}
            times = {a: [] for a in arms}
            same = {a: 0 for a in arms if a != "today"}
            nonempty = 0
            for item in items:
                for f in arms.values():   # warm
                    f(item)
                want = None
                for r in range(rounds):
                    order = list(arms.items())
                    order = order[r % len(order):] + order[:r % len(order)]
                    got = {}
                    for a, f in order:
                        t = time.perf_counter()
                        got[a] = f(item)
                        times[a].append((time.perf_counter() - t) * 1000)
                    if want is None:
                        want = got["today"]
                        nonempty += bool(want)
                        for a in same:
                            same[a] += got[a] == want
            out[name] = {"items": len(items), "nonempty": nonempty,
                         "identical": {a: f"{v} of {len(items)}" for a, v in same.items()},
                         "ms": {a: {"p50": pct(v, 50), "p90": pct(v, 90)} for a, v in times.items()}}
            log(json.dumps({name: out[name]}))
        # the per-term token cost alone (A's Python side): every scope's token of one word
        t = time.perf_counter()
        for _ in range(20):
            token_query(tok, scopes, ("term", "johnson", True))
        out["a_token_ms_per_term"] = round((time.perf_counter() - t) * 1000 / 20, 3)
    finally:
        srv.terminate()
    return out


# ----------------------------------------------------------------------------- scopes (A)
def scopes_cost(dsn: str, work: Path, words: Sequence[str]) -> list[dict]:
    """A's token match against the number of scopes a query carries (1 .. 6,848), on the
    per-scope token table (``prepare`` without ``--buckets``): timings and row counts only."""
    tok = Tokens((work / "index_root.bin").read_bytes(), "value-word")
    conn = connect(dsn)
    conn.execute("SET statement_timeout = '120s'")
    present = [r[0] for r in conn.execute(
        "SELECT DISTINCT crypto.comms_scope(o.audience_key) FROM ontology.objects o")]
    carried = present + [f"pad{i}" for i in range(6848)]
    out = []
    for word in words:
        for k in (1, 16, 64, 256, len(present), 6848):
            t = time.perf_counter()
            q = tsq(tok.token(s, b"p\0", word) for s in carried[:k])
            py = (time.perf_counter() - t) * 1000
            t = time.perf_counter()
            n = conn.execute("SELECT count(*) FROM ontology.value_word_tokens WHERE toks @@ "
                             "%s::tsquery", (q,)).fetchone()[0]
            out.append({"letters": len(word), "scopes": k, "py_ms": round(py, 2),
                        "sql_ms": round((time.perf_counter() - t) * 1000, 1), "rows": n})
    return out


# ----------------------------------------------------------------------------- readers
def readers(dsn: str, plain_dsn: str, work: Path, qdsn: str, rounds: int) -> dict:
    """Today against (B) at the reader's boundary: ``WordWindows.windows`` as plx.find and the
    other word readers read it (``word_rows``), on the plain copy (switch off) and on the
    sealed copy (switch read, the search process's socket). Per term: the first window and
    every window (the whole match), compared as the reader yields them."""
    import threading as _th
    import types as _ty
    from operating.pg.ontology_reader import WordWindows
    from operating.pg.records_search import terms
    from operating.pg.words import tsquery
    qs = questions(qdsn)
    word_terms = []
    for q in qs:
        try:
            ws = terms(q)
        except Exception:
            continue
        for w in ws:
            lw = w.lower()
            try:
                word_terms.append(tsquery('"' + lw + '"' + ("" if any(c.isdigit() for c in lw)
                                                             else "*")))
            except Exception:
                pass
    word_terms = sorted(set(word_terms))
    sock = str(work / "mem.sock")
    srv = subprocess.Popen([sys.executable, __file__, "serve", "--dsn", dsn, "--sock", sock,
                            "--pack", str(work / "pack.bin")], stdout=subprocess.PIPE, text=True)
    assert srv.stdout.readline().strip() == "READY"
    sealed_conn, plain_conn = connect(dsn), connect(plain_dsn)
    sealed_conn.execute("SELECT plx_crypto_set_keys(%s)", ((work / "pack.bin").read_bytes(),))
    on = {"PLX_CELLS_CRYPTO": "read", "PLX_SEALED_SEARCH": "1", "PLX_SEALED_SEARCH_REHEARSAL": "1",
          "PLX_SEALED_SEARCH_SOCKETS": sock}
    off = {"PLX_CELLS_CRYPTO": "off"}

    def reader(conn):
        return WordWindows(_ty.SimpleNamespace(_lock=_th.Lock(), _pg=conn))

    behind = {**on, "_behind": "1"}
    arms = {"today": (reader(plain_conn), off), "B": (reader(sealed_conn), on),
            "B_behind": (reader(sealed_conn), behind), "today_again": (reader(plain_conn), off)}

    def run(ww, env, q):
        os.environ.update({k: v for k, v in env.items() if not k.startswith("_")})
        ww.refresh()
        for k in ("kept", "estimates", "sealed"):   # every measured read pays its own work
            ww.facts.get(k, {}).clear()   # (the index's cut-off stays: one per data version)
        from unittest import mock as _mock
        from operating.sealed_search import cell_words as _cw
        # behind: a delta landed since the build, so every key is checked on the live table
        patch = _mock.patch.object(_cw, "current", lambda *_a: False) \
            if env.get("_behind") else None
        if patch:
            patch.start()
        try:
            t = time.perf_counter()
            it = ww.windows("value_text", q, 0)
            first = next(it, [])
            t1 = (time.perf_counter() - t) * 1000
            rest = [p for w in it for p in w]
            t_all = (time.perf_counter() - t) * 1000
        finally:
            if patch:
                patch.stop()
        return t_all, t1, sorted(first), sorted(first + rest)

    out: dict[str, Any] = {"terms": len(word_terms)}
    times = {a: {"first": [], "all": []} for a in arms}
    same = {a: {"first": 0, "all": 0} for a in arms if a != "today"}
    nonempty = 0
    try:
        for q in word_terms:
            for ww, env in arms.values():
                run(ww, env, q)   # warm
            want = None
            for r in range(rounds):
                order = list(arms.items())
                order = order[r % len(order):] + order[:r % len(order)]
                got = {}
                for a, (ww, env) in order:
                    t_all, t_first, first, every = run(ww, env, q)
                    times[a]["all"].append(t_all)
                    times[a]["first"].append(t_first)
                    got[a] = (first, every)
                if want is None:
                    want = got["today"]
                    nonempty += bool(want[1])
                    for a in same:
                        same[a]["first"] += got[a][0] == want[0]
                        same[a]["all"] += got[a][1] == want[1]
        out.update({"nonempty": nonempty,
                    "identical": {a: {k: f"{v} of {len(word_terms)}" for k, v in d.items()}
                                  for a, d in same.items()},
                    "ms": {a: {k: {"p50": pct(v, 50), "p90": pct(v, 90)} for k, v in d.items()}
                           for a, d in times.items()}})
    finally:
        srv.terminate()
        for k in on:
            os.environ.pop(k, None)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--dsn", required=True)
    p.add_argument("--work", required=True, type=Path)
    p.add_argument("--buckets", type=int, default=0)
    p.add_argument("--tokens-only", action="store_true")
    s = sub.add_parser("serve")
    s.add_argument("--dsn", required=True)
    s.add_argument("--sock", required=True)
    s.add_argument("--pack", required=True, type=Path)
    b = sub.add_parser("bench")
    b.add_argument("--dsn", required=True)
    b.add_argument("--work", required=True, type=Path)
    b.add_argument("--questions-dsn", required=True)
    b.add_argument("--scopes-total", type=int, required=True)
    b.add_argument("--record-scopes-total", type=int, required=True)
    b.add_argument("--rounds", type=int, default=5)
    b.add_argument("--out", type=Path)
    b.add_argument("--arms", default="today,A,B,today_again")
    c = sub.add_parser("scopes")
    c.add_argument("--dsn", required=True)
    c.add_argument("--work", required=True, type=Path)
    c.add_argument("--words", nargs="+", required=True)
    r = sub.add_parser("readers")
    r.add_argument("--dsn", required=True)
    r.add_argument("--plain-dsn", required=True)
    r.add_argument("--work", required=True, type=Path)
    r.add_argument("--questions-dsn", required=True)
    r.add_argument("--rounds", type=int, default=5)
    r.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    if args.cmd == "scopes":
        print(json.dumps(scopes_cost(args.dsn, args.work, args.words)))
        return 0
    if args.cmd == "readers":
        res = readers(args.dsn, args.plain_dsn, args.work, args.questions_dsn, args.rounds)
        text = json.dumps(res)
        if args.out:
            args.out.write_text(text)
        print(text)
        return 0
    if args.cmd == "prepare":
        prepare(args.dsn, args.work, buckets=args.buckets, tokens_only=args.tokens_only)
    elif args.cmd == "serve":
        serve(args.dsn, args.sock, args.pack)
    else:
        res = bench(args.dsn, args.work, args.questions_dsn, args.scopes_total,
                    args.record_scopes_total, args.rounds, args.arms.split(","))
        text = json.dumps(res, indent=1)
        if args.out:
            args.out.write_text(text)
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
